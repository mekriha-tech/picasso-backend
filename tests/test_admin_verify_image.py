"""Issue #111: the admin "Check an image" page. Admin only, rate limited, size limited, and no
public route anywhere reveals the mark."""
import io
import json
import re
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.admin_panel import verify_routes
from app.admin_panel.auth import get_session_admin_user
from app.db.session import get_db
from app.main import app
from app.services import image_processing, image_verification
from app.services.rate_limit import RateLimiter
from tests.fakes import InMemoryStorage
from tests.mark_helpers import cropped, reencode, scaled, textured, to_bytes
from tests.test_artwork_images_service import setup_artwork, svc

PAGE = "/admin/verify-image"


class Checker:
    def __init__(self, client, harness):
        self.c, self.h = client, harness
        self.store = InMemoryStorage()
        self.artwork_id = harness.make_artwork(harness.make_artist("Elena Frost"), title="Monsoon Study")
        self.original = textured(1100, 760, seed=21)

    def upload_artwork(self):
        async def go():
            async with self.h.session() as s:
                return await svc.add_image(s, self.store, self.artwork_id, to_bytes(self.original))

        image = self.h.run(go())
        return Image_open(self.store.objects[image.storage_key][0])

    def token(self):
        return re.search(r'name="csrf_token" value="([^"]+)"', self.c.get(PAGE).text).group(1)

    def post(self, blob, output="html", token=True, name="suspect.png", **kw):
        data = {"output": output}
        if token is True:
            data["csrf_token"] = self.token()
        files = {"file": (name, blob, "image/png")} if blob is not None else {"other": ("x", b"1")}
        return self.c.post(PAGE, data=data, files=files, follow_redirects=False, **kw)


def Image_open(blob):
    from PIL import Image

    return Image.open(io.BytesIO(blob)).convert("RGB")


@pytest.fixture
def checker(harness):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    admin = SimpleNamespace(id=uuid.uuid4())
    app.dependency_overrides[get_session_admin_user] = lambda: admin
    verify_routes.limiter.reset()
    yield Checker(TestClient(app), harness)
    app.dependency_overrides.clear()
    verify_routes.limiter.reset()


# ---- access ----

def test_page_and_check_need_an_admin_login():
    app.dependency_overrides.clear()
    c = TestClient(app)
    for r in (c.get(PAGE, follow_redirects=False), c.post(PAGE, files={"file": ("a.png", b"x")}, follow_redirects=False)):
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"


def test_a_logged_in_non_admin_is_turned_away(harness):
    from app.admin_panel.auth import AdminAuthRequired

    def deny():
        raise AdminAuthRequired()

    app.dependency_overrides[get_session_admin_user] = deny
    try:
        r = TestClient(app).get(PAGE, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    finally:
        app.dependency_overrides.clear()


def test_no_public_route_exposes_verification_or_the_registry():
    for route in app.routes:
        path = getattr(route, "path", "")
        if "verify" in path or "fingerprint" in path or "evidence" in path:
            assert path.startswith("/admin/"), path
    spec = json.dumps(app.openapi())
    assert "verify" not in spec.lower() and "fingerprint" not in spec.lower()
    c = TestClient(app)
    for path in ("/api/v1/verify-image", "/api/v1/admin/verify-image", "/api/v1/images/verify", "/verify-image"):
        assert c.post(path, files={"file": ("a.png", b"x")}).status_code in (404, 405)


def test_form_has_csrf_and_three_outputs(checker):
    html = checker.c.get(PAGE).text
    assert 'name="csrf_token"' in html and 'value="json"' in html and 'value="text"' in html
    assert "Check an image" in html


# ---- verification ----

def test_a_marked_image_after_save_as_is_proven_with_artwork_and_artist(checker):
    stored = checker.upload_artwork()
    suspect = to_bytes(reencode(scaled(cropped(stored, 0.9), 0.8), "JPEG", 80), "JPEG", quality=80)
    r = checker.post(suspect)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "PROOF OF ORIGIN" in r.text and "Monsoon Study" in r.text and "Elena Frost" in r.text
    assert "in our registry: <strong>yes</strong>" in r.text


def test_the_unmarked_original_is_not_proven_but_may_be_flagged_similar(checker):
    checker.upload_artwork()
    r = checker.post(to_bytes(checker.original))
    assert r.status_code == 200 and "PROOF OF ORIGIN" not in r.text
    assert "SIMILAR PICTURE" in r.text and "Monsoon Study" in r.text and "hint" in r.text


def test_an_unrelated_image_finds_nothing(checker):
    checker.upload_artwork()
    r = checker.post(to_bytes(textured(900, 600, seed=77)))
    assert "NOTHING FOUND" in r.text and "PROOF" not in r.text


def test_json_evidence_is_a_signed_download(checker):
    stored = checker.upload_artwork()
    r = checker.post(to_bytes(stored), output="json")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"
    report = r.json()
    assert report["level"] == "proof" and report["registered_origin"]["artist_name"] == "Elena Frost"
    assert report["suspect_file"]["sha256"] and report["invisible_mark"]["registered"] is True
    assert image_verification.signature_valid(report)
    report["registered_origin"]["artist_name"] = "Somebody Else"
    assert not image_verification.signature_valid(report)  # editing the evidence is detectable


def test_text_evidence_is_readable_and_names_its_limits(checker):
    stored = checker.upload_artwork()
    r = checker.post(to_bytes(stored), output="text")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "attachment" in r.headers["content-disposition"]
    for needle in ("PROOF OF ORIGIN", "Monsoon Study", "Elena Frost", "sha256", "Limits", "Signature"):
        assert needle in r.text


def test_the_image_bytes_are_never_logged_or_echoed(checker, caplog):
    stored = checker.upload_artwork()
    blob = to_bytes(stored)
    with caplog.at_level("INFO", logger="app.admin_panel.verify_routes"):
        r = checker.post(blob)
    assert blob[:64] not in r.content
    assert all(blob[100:140].hex() not in rec.getMessage() for rec in caplog.records)
    assert any("sha256=" in rec.getMessage() for rec in caplog.records)


# ---- input checks ----

def test_a_non_image_is_refused_with_the_standard_message(checker):
    r = checker.post(b"definitely not an image")
    assert r.status_code == 422 and image_processing.INVALID_IMAGE_MESSAGE in r.text


def test_an_oversize_file_is_refused(checker):
    r = checker.post(b"\x00" * (image_processing.MAX_UPLOAD_BYTES + 400_000))
    assert r.status_code == 413


def test_a_pixel_bomb_is_refused(checker):
    from PIL import Image

    big = Image.new("L", (7000, 7000))  # 49 MP, compresses to almost nothing
    r = checker.post(to_bytes(big, "PNG", compress_level=9))
    assert r.status_code == 422 and image_processing.TOO_MANY_PIXELS_MESSAGE in r.text


def test_missing_file_and_missing_csrf(checker):
    assert checker.post(None).status_code == 422
    assert checker.post(to_bytes(checker.original), token=False).status_code == 403


def test_no_content_length_is_refused(checker):
    def gen():
        yield b"x"

    r = checker.c.post(PAGE, content=gen(), headers={"content-type": "multipart/form-data; boundary=x"})
    assert r.status_code == 411


def test_checks_are_rate_limited_per_admin(checker):
    blob = to_bytes(textured(300, 300))
    codes = [checker.post(blob).status_code for _ in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429
    assert verify_routes.RATE_LIMIT_MESSAGE in checker.post(blob).text


def test_only_one_check_runs_at_a_time(checker):
    import asyncio

    async def hold():
        async with verify_routes._busy:
            return checker.post(to_bytes(textured(300, 300))).status_code

    assert asyncio.new_event_loop().run_until_complete(hold()) == 429


def test_rate_limiter_window_slides():
    now = [0.0]
    lim = RateLimiter(2, 10, clock=lambda: now[0])
    assert lim.allow("a") and lim.allow("a") and not lim.allow("a")
    assert lim.allow("b")
    now[0] = 11
    assert lim.allow("a")
