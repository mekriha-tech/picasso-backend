"""Admin tool (issue #111): did this image come from Canvico?

    python scripts/verify_image.py suspect.jpg
    python scripts/verify_image.py https://example.com/some/picture.jpg
    python scripts/verify_image.py suspect.jpg --evidence-json evidence.json --evidence-text evidence.txt
    python scripts/verify_image.py --check-evidence evidence.json     # tamper check of a saved file

Reads the hidden mark, looks up the registry in the database this environment points at
(DATABASE_URL) and prints the artwork, artist, upload date and how sure the match is. It only
READS: it never writes to the database, never uploads and never changes the image. The mark key
(FORENSIC_MARK_KEY, or SECRET_KEY if that is unset) must be the one the server uses, otherwise the
mark cannot be read.

Only people who can run this have the database credentials, which is the admin boundary. The same
check is available to a logged-in admin in the admin panel ("Check an image"). Do not share the
output outside the owner and a takedown request: it names the artist.
"""
import argparse
import asyncio
import ipaddress
import json
import socket
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

MAX_BYTES = 15 * 1024 * 1024
MAX_REDIRECTS = 3


class VerifyRefused(Exception):
    pass


def _check_public_host(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise VerifyRefused("Only http(s) URLs can be fetched.")
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as exc:
        raise VerifyRefused(f"Cannot resolve {parsed.hostname}: {exc}")
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if not addr.is_global:
            raise VerifyRefused("Refusing to fetch from a private or local address.")


def fetch_url(url: str) -> bytes:
    """Bounded download of a public image URL. Redirects are followed by hand so every hop is
    checked (no bouncing to an internal address)."""
    import httpx

    for _ in range(MAX_REDIRECTS + 1):
        _check_public_host(url)
        with httpx.stream("GET", url, timeout=30, follow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                url = urljoin(url, resp.headers["location"])
                continue
            resp.raise_for_status()
            data = bytearray()
            for chunk in resp.iter_bytes():
                data += chunk
                if len(data) > MAX_BYTES:
                    raise VerifyRefused("The file is larger than 15 MB.")
            return bytes(data)
    raise VerifyRefused("Too many redirects.")


def parse_args(argv):
    p = argparse.ArgumentParser(description="Check whether an image came from Canvico (read only).")
    p.add_argument("source", nargs="?", help="a file path or an http(s) URL")
    p.add_argument("--evidence-json", type=Path, help="also write the signed evidence JSON here")
    p.add_argument("--evidence-text", type=Path, help="also write the text evidence here")
    p.add_argument("--check-evidence", type=Path, help="verify the signature of a saved evidence JSON and exit")
    args = p.parse_args(argv)
    if not args.check_evidence and not args.source:
        p.error("give a file or URL to check")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    from app.services import image_verification

    if args.check_evidence:
        report = json.loads(args.check_evidence.read_text(encoding="utf-8"))
        ok = image_verification.signature_valid(report)
        print("Signature valid: this file is unchanged since it was produced." if ok
              else "SIGNATURE INVALID: the file was edited, or was made with another key.")
        return 0 if ok else 1

    from app.db.session import AsyncSessionLocal
    from app.services import image_processing

    try:
        if args.source.startswith(("http://", "https://")):
            data = fetch_url(args.source)
        else:
            path = Path(args.source)
            if path.stat().st_size > image_processing.MAX_UPLOAD_BYTES:
                raise VerifyRefused(image_processing.TOO_LARGE_MESSAGE)
            data = path.read_bytes()
        analysis = image_verification.analyse_suspect(data)
    except (VerifyRefused, image_processing.InvalidImageError, image_processing.ImageTooLargeError,
            OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    async def go() -> dict:
        async with AsyncSessionLocal() as db:  # read only: nothing is added, nothing is committed
            report = await image_verification.build_report(db, analysis)
            await db.rollback()
            return report

    report = asyncio.run(go())
    print(image_verification.render_text(report))
    if args.evidence_json:
        args.evidence_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Evidence JSON written to {args.evidence_json}")
    if args.evidence_text:
        args.evidence_text.write_text(image_verification.render_text(report), encoding="utf-8")
        print(f"Evidence text written to {args.evidence_text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
