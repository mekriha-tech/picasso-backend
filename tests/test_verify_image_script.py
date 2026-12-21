"""scripts/verify_image.py (issue #111): read only, bounded, no fetching from private addresses."""
import hashlib
import importlib.util
import json
import socket
import sys
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.models.image_fingerprint import ImageFingerprint
from app.services import image_verification
from tests.fakes import InMemoryStorage
from tests.mark_helpers import reencode, scaled, textured, to_bytes
from tests.test_artwork_images_service import setup_artwork, svc

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "verify_image.py"


def load():
    spec = importlib.util.spec_from_file_location("verify_image_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["verify_image_script"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def world(harness, monkeypatch, tmp_path):
    import app.db.session as session

    monkeypatch.setattr(session, "AsyncSessionLocal", harness.maker)
    st = InMemoryStorage()
    aid = harness.make_artwork(harness.make_artist("Elena Frost"), title="Monsoon Study")
    src = textured(1000, 700, seed=31)

    async def go():
        async with harness.session() as s:
            return await svc.add_image(s, st, aid, to_bytes(src))

    image = harness.run(go())
    from PIL import Image
    import io

    stored = Image.open(io.BytesIO(st.objects[image.storage_key][0])).convert("RGB")
    suspect = tmp_path / "suspect.jpg"
    suspect.write_bytes(to_bytes(scaled(stored, 0.7), "JPEG", quality=80))
    return harness, suspect


def count(h):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(func.count()).select_from(ImageFingerprint))).scalar_one()

    return h.run(go())


def test_prints_artwork_artist_and_confidence_and_changes_nothing(world, capsys, tmp_path):
    h, suspect = world
    before, digest = count(h), hashlib.sha256(suspect.read_bytes()).hexdigest()
    out_json, out_txt = tmp_path / "e.json", tmp_path / "e.txt"
    code = load().main([str(suspect), "--evidence-json", str(out_json), "--evidence-text", str(out_txt)])
    text = capsys.readouterr().out
    assert code == 0 and "PROOF OF ORIGIN" in text and "Monsoon Study" in text and "Elena Frost" in text
    assert count(h) == before and hashlib.sha256(suspect.read_bytes()).hexdigest() == digest
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert image_verification.signature_valid(report) and "Signature" in out_txt.read_text(encoding="utf-8")


def test_check_evidence_detects_tampering(world, tmp_path, capsys):
    h, suspect = world
    mod = load()
    evidence = tmp_path / "e.json"
    mod.main([str(suspect), "--evidence-json", str(evidence)])
    capsys.readouterr()
    assert mod.main(["--check-evidence", str(evidence)]) == 0
    data = json.loads(evidence.read_text(encoding="utf-8"))
    data["conclusion"] = "edited"
    evidence.write_text(json.dumps(data), encoding="utf-8")
    assert mod.main(["--check-evidence", str(evidence)]) == 1
    assert "INVALID" in capsys.readouterr().out


def test_a_bad_file_is_refused_cleanly(world, tmp_path, capsys):
    bad = tmp_path / "x.png"
    bad.write_bytes(b"nope")
    assert load().main([str(bad)]) == 2
    assert load().main([str(tmp_path / "missing.png")]) == 2


def test_urls_to_private_or_local_addresses_are_refused(monkeypatch):
    mod = load()
    for host, ip in (("localhost", "127.0.0.1"), ("internal.example", "10.0.0.5"),
                     ("meta.example", "169.254.169.254"), ("v6.example", "::1")):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, ip=ip, **k: [(0, 0, 0, "", (ip, 0))])
        with pytest.raises(mod.VerifyRefused):
            mod.fetch_url(f"http://{host}/a.jpg")
    with pytest.raises(mod.VerifyRefused):
        mod.fetch_url("file:///etc/passwd")
    with pytest.raises(mod.VerifyRefused):
        mod.fetch_url("ftp://example.com/a.jpg")


def test_a_redirect_to_a_private_address_is_refused(monkeypatch):
    import httpx

    mod = load()

    def resolve(host, *a, **k):
        return [(0, 0, 0, "", ("93.184.216.34" if host == "public.example" else "127.0.0.1", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)

    class Resp:
        status_code, headers = 302, {"location": "http://localhost/secret"}

        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(httpx, "stream", lambda *a, **k: Resp())
    with pytest.raises(mod.VerifyRefused):
        mod.fetch_url("http://public.example/a.jpg")


def test_the_script_has_no_write_path_to_the_database():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "commit(" not in source and ".add(" not in source and "delete(" not in source
