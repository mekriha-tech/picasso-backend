"""Admin-only check of a suspect image against the fingerprint registry (issue #111).

Used by scripts/verify_image.py and the admin page "Check an image". It never modifies anything
(it only reads the registry) and never keeps or logs the image bytes. There is deliberately no
public endpoint: showing the public what the mark is, or whether it was found, would help
somebody remove it.

Result, in order of weight:
1. the invisible mark decodes AND its id is in our registry -> proof of origin;
2. the picture is perceptually close to a registered image -> a similarity hint only;
3. otherwise nothing is claimed. Absence of a mark proves nothing (screenshots, re-creations and
   heavy edits can lose it).
"""
import hashlib
import hmac
import io
import json
from datetime import datetime, timezone

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.image_fingerprint import ImageFingerprint
from app.services import forensic_mark, fingerprints, image_processing, perceptual_hash

REPORT_VERSION = 1

LIMITS = [
    "Screenshots and heavy edits can remove the invisible mark; its absence proves nothing.",
    "A perceptual-hash match shows similarity only. It is a pointer for a human to compare "
    "the pictures, not proof of copying.",
    "Only a decoded invisible mark that is present in the registry is proof of origin.",
]


def _signing_key() -> bytes:
    return hashlib.sha256(b"canvico-evidence-signature/" + forensic_mark.embed_key()).digest()


def _canonical(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign(report: dict) -> dict:
    body = {k: v for k, v in report.items() if k != "signature"}
    value = hmac.new(_signing_key(), _canonical(body), hashlib.sha256).hexdigest()
    return {**body, "signature": {
        "algorithm": "HMAC-SHA256", "value": value,
        "note": "Proves this file was produced by the Canvico admin tool and not edited since. "
                "It can only be checked by the owner of the server key.",
    }}


def signature_valid(report: dict) -> bool:
    given = (report.get("signature") or {}).get("value", "")
    body = {k: v for k, v in report.items() if k != "signature"}
    expected = hmac.new(_signing_key(), _canonical(body), hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(given), expected)


def analyse_suspect(data: bytes) -> dict:
    """CPU-bound: validates the file, then reads the mark and hashes the picture. Raises the same
    InvalidImageError / ImageTooLargeError as an upload. Run it in a worker thread."""
    fmt = None
    try:
        fmt = Image.open(io.BytesIO(data)).format
    except Exception:
        pass  # load_image below gives the proper error
    img, _ = image_processing.load_image(data)
    detection = forensic_mark.detect(img)
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "format": fmt,
        "width": img.width,
        "height": img.height,
        "detection": detection,
        "variants": perceptual_hash.variants(img),
    }


async def _describe(db: AsyncSession, row: ImageFingerprint) -> dict:
    artwork = await db.get(Artwork, row.artwork_id) if row.artwork_id else None
    artist = await db.get(ArtistProfile, row.artist_profile_id) if row.artist_profile_id else None
    if artwork is not None and artist is None:
        artist = await db.get(ArtistProfile, artwork.artist_id)
    exact = row.source == "upload"
    return {
        "artwork_image_id": str(row.artwork_image_id) if row.artwork_image_id else None,
        "application_photo_id": str(row.application_work_id) if row.application_work_id else None,
        "image_still_exists": row.artwork_image_id is not None,
        "artwork_id": str(row.artwork_id) if row.artwork_id else None,
        "artwork_title": artwork.title if artwork else None,
        "artwork_slug": artwork.slug if artwork else None,
        "artwork_created_at": artwork.created_at.isoformat() if artwork and artwork.created_at else None,
        "artist_profile_id": str(artist.id) if artist else None,
        "artist_name": artist.display_name if artist else None,
        "recorded_at": row.created_at.isoformat() if row.created_at else None,
        "recorded_by": row.source,
        "upload_date_note": (
            "recorded_at is the moment the image was uploaded."
            if exact else
            "recorded_at is when the fingerprint was computed later from the stored file, NOT the "
            "upload date; artwork_created_at is the latest the image can have been uploaded."
        ),
    }


async def build_report(db: AsyncSession, analysis: dict, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    detection: forensic_mark.Detection = analysis["detection"]

    mark = {
        "detected": detection.found,
        "mark_id": detection.mark_id,
        "registered": False,
        "sync_score": round(detection.sync_score, 2),
        "corrected_bytes": detection.corrected_bytes,
        "bit_agreement": round(detection.bit_agreement, 3),
        "estimated_scale": round(detection.scale, 4) if detection.scale else None,
        "mirrored": detection.mirrored,
        "note": detection.reason,
    }
    registered_row = None
    if detection.found:
        registered_row = await fingerprints.find_mark(db, detection.mark_id)
        mark["registered"] = registered_row is not None
        mark["note"] = (
            "The hidden Canvico mark was read and its id is in the registry."
            if registered_row else
            "A mark with a valid error-correcting code was read, but its id is not in this registry "
            "(a mark from another deployment or key, or a database restored without the registry). "
            "Do not rely on it."
        )

    hash_matches = await fingerprints.nearest_hashes(db, analysis["variants"])
    similar = []
    for match in hash_matches:
        info = await _describe(db, match.row)
        similar.append({
            **info, "hamming_distance": match.distance, "of_64_bits": 64,
            "assessment": perceptual_hash.describe(match.distance), "suspect_orientation": match.orientation,
        })

    proven = await _describe(db, registered_row) if registered_row else None
    if proven:
        conclusion = (
            "PROOF OF ORIGIN: the hidden Canvico mark in this image is registered to "
            f"{proven['artwork_title'] or 'an image that no longer exists'}"
            f"{' by ' + proven['artist_name'] if proven['artist_name'] else ''}."
        )
        level = "proof"
    elif similar and similar[0]["hamming_distance"] <= perceptual_hash.CLOSE:
        conclusion = ("SIMILAR PICTURE (no hidden mark read): this looks like the registered image "
                      f"{similar[0]['artwork_title'] or similar[0]['artwork_image_id']}. Compare the pictures "
                      "yourself; this is a hint, not proof.")
        level = "similar"
    elif similar:
        conclusion = "POSSIBLE SIMILARITY: weak matches only. Look at them before drawing any conclusion."
        level = "weak"
    else:
        conclusion = "NOTHING FOUND: no readable mark and no similar registered picture. This does not prove the image is not ours."
        level = "none"

    report = {
        "report_version": REPORT_VERSION,
        "generated_at": now.isoformat(),
        "suspect_file": {k: analysis[k] for k in ("sha256", "bytes", "format", "width", "height")},
        "conclusion": conclusion,
        "level": level,
        "invisible_mark": mark,
        "registered_origin": proven,
        "similar_pictures": similar,
        "suspect_perceptual_hash": perceptual_hash.to_hex(analysis["variants"]["as is"]),
        "key_label": forensic_mark.key_fingerprint(forensic_mark.embed_key()),
        "limits": LIMITS,
    }
    return sign(report)


def render_text(report: dict) -> str:
    f, m = report["suspect_file"], report["invisible_mark"]
    lines = [
        "CANVICO - IMAGE ORIGIN CHECK",
        f"Generated: {report['generated_at']}",
        "",
        f"Suspect file: sha256 {f['sha256']}",
        f"              {f['format']}, {f['width']} x {f['height']} px, {f['bytes']} bytes",
        "",
        f"RESULT: {report['conclusion']}",
        "",
        "Invisible mark",
        f"  read: {'yes' if m['detected'] else 'no'}"
        + (f"   id: {m['mark_id']}   in registry: {'yes' if m['registered'] else 'NO'}" if m["detected"] else ""),
        f"  sync score {m['sync_score']}, corrected bytes {m['corrected_bytes']}, "
        f"bit agreement {m['bit_agreement']}, scale {m['estimated_scale']}, mirrored {m['mirrored']}",
        f"  {m['note']}",
    ]
    origin = report.get("registered_origin")
    if origin:
        lines += ["", "Registered origin (from the hidden mark)"] + _origin_lines(origin)
    if report["similar_pictures"]:
        lines += ["", "Similar registered pictures (perceptual hash, 64 bits)"]
        for item in report["similar_pictures"]:
            lines.append(f"  distance {item['hamming_distance']}/64 ({item['assessment']}, "
                         f"suspect {item['suspect_orientation']})")
            lines += _origin_lines(item, indent="    ")
    lines += ["", "Limits"] + [f"  - {x}" for x in report["limits"]]
    sig = report["signature"]
    lines += ["", f"Signature ({sig['algorithm']}, key label {report['key_label']}): {sig['value']}",
              "The signed JSON version of this report is the authoritative record."]
    return "\n".join(lines) + "\n"


def _origin_lines(o: dict, indent: str = "  ") -> list[str]:
    return [
        f"{indent}artwork: {o['artwork_title'] or '(unknown or deleted)'} [{o['artwork_id']}]",
        f"{indent}artist: {o['artist_name'] or '(unknown)'} [{o['artist_profile_id']}]",
        f"{indent}recorded: {o['recorded_at']} ({o['recorded_by']}); artwork created {o['artwork_created_at']}",
        f"{indent}{o['upload_date_note']}",
    ]
