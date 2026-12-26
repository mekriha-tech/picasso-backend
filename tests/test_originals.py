"""Private original uploads (issue #120). In-memory storage and fake SDK clients only.

The hybrid the owner chose: display copies on Cloudinary (`store`), originals on R2 (`vault`)."""
import io
import json
import random
import re
import uuid
import zlib
from types import SimpleNamespace

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.admin_panel.auth import get_session_admin_user
from app.core.config import settings
from app.core.security import get_password_hash
from app.db.session import get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.application_work import ApplicationWork
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services import artist_applications, artwork_admin, image_processing, originals
from app.services import artwork_images as svc
from app.services import storage as storage_mod
from app.services.image_backup import LocalDirTarget, backup_images
from app.services.image_migration import Fetched
from app.services.storage import (
    CloudinaryStorage,
    S3Storage,
    StorageError,
    StorageNotConfiguredError,
    StorageTooLargeError,
    get_image_storage,
)
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage
from tests.test_artwork_images_service import images, setup_artwork


def add(h, store, aid, data=None):
    async def go():
        async with h.session() as s:
            return await svc.add_image(s, store, aid, data or make_image_bytes())

    return h.run(go())


def rows(h, model):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(model))).scalars().all()

    return h.run(go())


@pytest.fixture
def store():
    return InMemoryStorage(provider="cloudinary")


@pytest.fixture(autouse=True)
def vault(monkeypatch, store):
    """ORIGINALS_STORAGE=r2, on a second store."""
    vault = InMemoryStorage(provider="r2", base="https://never-public.test")
    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", "r2")
    monkeypatch.setattr(
        storage_mod, "private_storage_for_provider",
        lambda provider: {"r2": vault, "cloudinary": store}[provider],
    )
    return vault


@pytest.fixture
def client(harness, store):
    async def override_db():
        async with harness.session() as s:
            yield s

    async def session_admin(request: Request, db=Depends(get_db)):
        # The real check. Only difference: SQLite needs the cookie's id as a UUID where Postgres
        # accepts the string.
        raw = request.session.get("admin_user_id")
        session = {"admin_user_id": uuid.UUID(raw)} if raw else {}
        return await get_session_admin_user(SimpleNamespace(session=session), db)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = session_admin
    app.dependency_overrides[get_image_storage] = lambda: store
    # https: the session cookie may be Secure.
    yield TestClient(app, base_url="https://testserver")
    app.dependency_overrides.clear()


def mk_user(h, *, is_admin, email="boss@example.test"):
    async def go():
        async with h.session() as s:
            u = User(email=email, full_name="Boss", is_admin=is_admin,
                     password_hash=get_password_hash("pw-pw-pw-123"))
            s.add(u)
            await s.commit()
            return u

    return h.run(go())


def login(client, email="boss@example.test"):
    return client.post(
        "/admin/login", data={"email": email, "password": "pw-pw-pw-123"}, follow_redirects=False
    )


def original_url(aid, image_id):
    return f"/admin/artworks/{aid}/images/{image_id}/original"


# ---------- storing ----------

def test_upload_stores_the_untouched_original_privately(harness, store, vault):
    aid = setup_artwork(harness)
    data = make_image_bytes("PNG", size=(2000, 1200))
    img = add(harness, store, aid, data)

    assert img.original_storage_key.startswith("staging/originals/")
    assert img.original_storage_key.endswith(".png")
    assert vault.private_objects == {img.original_storage_key: (data, "image/png")}
    assert img.original_storage_provider == "r2"
    assert (img.original_width_px, img.original_height_px) == (2000, 1200)
    assert img.original_size_bytes == len(data)
    # never among the public objects, and not derivable from the public keys
    assert store.private_objects == {} and img.original_storage_key not in store.objects
    name = img.original_storage_key.rsplit("/", 1)[1].split(".")[0]
    assert name not in img.url and name not in img.preview_url


def test_failed_original_upload_leaves_nothing(harness, store, vault):
    aid = setup_artwork(harness)
    vault.fail_private = True
    with pytest.raises(StorageError):
        add(harness, store, aid)
    assert store.objects == {} and vault.private_objects == {}
    assert images(harness, aid) == []


def test_failed_derivative_upload_removes_the_original(harness, vault):
    aid = setup_artwork(harness)
    store = InMemoryStorage(fail_put_after=1)
    with pytest.raises(StorageError):
        add(harness, store, aid)
    assert store.objects == {} and vault.private_objects == {}
    assert images(harness, aid) == []


def test_file_too_large_for_the_provider_is_a_413_error(harness, store, vault):
    aid = setup_artwork(harness)
    vault.private_limit = 10
    with pytest.raises(image_processing.ImageTooLargeError) as e:
        add(harness, store, aid)
    assert "Image storage accepts files up to" in str(e.value)
    assert store.objects == {} and vault.private_objects == {}


def test_bulk_upload_stores_originals(harness, store, vault):
    from app.services import bulk_artworks

    artist = harness.make_artist("Bulk Artist")
    data = make_image_bytes()

    async def go():
        async with harness.session() as s:
            return await bulk_artworks.upload_photo(s, store, artist, "a.jpg", data, set())

    assert harness.run(go()).outcome == "created"
    assert [d for d, _ in vault.private_objects.values()] == [data]


# ---------- location data ----------

def gps_image(fmt):
    img = Image.new("RGB", (64, 48), (10, 120, 200))
    exif = Image.Exif()
    exif[0x010F] = "CameraMaker"
    exif[0x8825] = {1: "N", 2: (12.0, 34.0, 56.0), 3: "E", 4: (77.0, 35.0, 1.0)}
    xmp = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:Description '
           b'exif:GPSLatitude="12,34.5N"><exif:GPSLongitude>77,35.0E</exif:GPSLongitude>'
           b"</rdf:Description></x:xmpmeta>")
    buf = io.BytesIO()
    kwargs = {"exif": exif.tobytes()}
    if fmt != "PNG":
        kwargs["xmp"] = xmp
    img.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_location_is_removed_without_touching_pixels(fmt):
    data = gps_image(fmt)
    out = originals.strip_location(data)
    assert len(out) == len(data)
    before, after = Image.open(io.BytesIO(data)), Image.open(io.BytesIO(out))
    after.load()  # still a valid file (PNG chunk CRCs included)
    assert before.tobytes() == after.tobytes()
    assert not after.getexif().get_ifd(0x8825)
    assert after.getexif()[0x010F] == "CameraMaker"  # only location goes
    assert b"12,34.5N" not in out and b"77,35.0E" not in out
    if fmt == "PNG":
        i = out.index(b"eXIf")
        length = int.from_bytes(out[i - 4:i], "big")
        assert zlib.crc32(out[i:i + 4 + length]) == int.from_bytes(out[i + 4 + length:i + 8 + length], "big")


def test_file_without_location_is_byte_identical():
    for fmt in ("JPEG", "PNG", "WEBP"):
        data = make_image_bytes(fmt)
        assert originals.strip_location(data) is data


def test_damaged_metadata_does_not_break_the_upload():
    data = b"\xff\xd8\xff\xe1\x00\x10Exif\x00\x00II*\x00\xff\xff\xff\x7f\xff\xd9"
    assert originals.strip_location(data) == data


def test_stored_original_has_no_gps(harness, store, vault):
    add(harness, store, setup_artwork(harness), gps_image("JPEG"))
    [(data, _)] = vault.private_objects.values()
    assert not Image.open(io.BytesIO(data)).getexif().get_ifd(0x8825)


# ---------- never public ----------

def test_no_public_or_artist_response_or_schema_exposes_the_original(harness, store, client):
    aid = setup_artwork(harness)
    img = add(harness, store, aid)

    async def publish():
        async with harness.session() as s:
            a = await s.get(Artwork, aid)
            a.status = "published"
            await s.commit()
            return a.slug

    slug = harness.run(publish())
    admin = mk_user(harness, is_admin=True)
    from app.core.security import create_access_token

    headers = {"Authorization": f"Bearer {create_access_token(subject=str(admin.id))}"}
    texts = [
        client.get("/api/v1/artworks").text,
        client.get(f"/api/v1/artworks/{slug}").text,
        client.get(f"/api/v1/admin/artworks/{aid}/images", headers=headers).text,
        json.dumps(app.openapi()),
    ]
    assert img.url in texts[2]
    for text in texts:
        assert "originals/" not in text and "original_storage" not in text
        assert "original_size" not in text and "original_width" not in text


# ---------- admin download ----------

def test_anonymous_and_non_admin_are_refused(harness, store, client):
    aid = setup_artwork(harness)
    img = add(harness, store, aid)
    url = original_url(aid, img.id)

    r = client.get(url, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"

    user = mk_user(harness, is_admin=False, email="plain@example.test")
    assert login(client, "plain@example.test").status_code == 401
    assert client.get(url, follow_redirects=False).headers["location"] == "/admin/login"

    # a live admin session stops working the moment the account stops being an admin
    mk_user(harness, is_admin=True, email="former@example.test")
    assert login(client, "former@example.test").status_code == 303

    async def demote():
        async with harness.session() as s:
            row = (await s.execute(select(User).where(User.email == "former@example.test"))).scalar_one()
            row.is_admin = False
            await s.commit()

    harness.run(demote())
    assert client.get(url, follow_redirects=False).headers["location"] == "/admin/login"
    from app.core.security import create_access_token

    r = client.get(
        url, follow_redirects=False,
        headers={"Authorization": f"Bearer {create_access_token(subject=str(user.id))}"},
    )
    assert r.headers["location"] == "/admin/login"
    assert rows(harness, AdminAuditLog) == []


def test_admin_downloads_the_original_and_it_is_logged(harness, store, client, caplog, vault):
    aid = setup_artwork(harness)
    data = make_image_bytes("JPEG", size=(1800, 900))
    img = add(harness, store, aid, data)
    admin = mk_user(harness, is_admin=True)
    assert login(client).status_code == 303

    page = client.get(f"/admin/artworks/{aid}/edit").text
    assert f'href="{original_url(aid, img.id)}"' in page
    assert "1800 x 900 px" in page and "KB" in page
    assert img.original_storage_key not in page

    r = client.get(original_url(aid, img.id))
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["x-content-type-options"] == "nosniff"

    [log] = rows(harness, AdminAuditLog)
    assert log.actor_id == admin.id and log.actor_email == "boss@example.test"
    assert log.artwork_id == aid and str(img.id) in log.action and log.created_at
    assert img.original_storage_key not in caplog.text


def test_image_without_original_says_so(harness, store, client):
    aid = setup_artwork(harness)

    async def go():
        async with harness.session() as s:
            row = ArtworkImage(artwork_id=aid, url="https://img.test/old.webp", is_primary=True)
            s.add(row)
            await s.commit()
            return row.id

    image_id = harness.run(go())
    mk_user(harness, is_admin=True)
    login(client)
    assert "Original not stored, re-upload to add it" in client.get(f"/admin/artworks/{aid}/edit").text
    r = client.get(original_url(aid, image_id), follow_redirects=False)
    assert r.status_code == 303 and "Original%20not%20stored" in r.headers["location"]


def test_download_needs_the_matching_artwork(harness, store, client):
    aid, other = setup_artwork(harness), setup_artwork(harness)
    img = add(harness, store, aid)
    mk_user(harness, is_admin=True)
    login(client)
    r = client.get(original_url(other, img.id), follow_redirects=False)
    assert r.status_code == 303


# ---------- deleting ----------

def test_deleting_an_image_deletes_its_original(harness, store, vault):
    aid = setup_artwork(harness)
    keep, gone = add(harness, store, aid), add(harness, store, aid)

    async def go():
        async with harness.session() as s:
            await svc.delete_image(s, store, aid, gone.id)

    harness.run(go())
    assert list(vault.private_objects) == [keep.original_storage_key]


def test_deleting_an_artwork_deletes_its_originals_only(harness, store, vault):
    aid = setup_artwork(harness)
    img = add(harness, store, aid)

    async def go():
        async with harness.session() as s:
            await artwork_admin.delete_artwork(s, await s.get(Artwork, aid), store)

    harness.run(go())
    assert vault.private_objects == {}
    assert len(store.objects) == 2  # soft delete keeps the display copies, as before
    [row] = rows(harness, ArtworkImage)
    assert row.id == img.id and row.original_storage_key is None


def test_a_storage_failure_does_not_block_artwork_deletion(harness, store, vault):
    aid = setup_artwork(harness)
    img = add(harness, store, aid)
    vault.fail_private_delete = True

    async def go():
        async with harness.session() as s:
            await artwork_admin.delete_artwork(s, await s.get(Artwork, aid), store)

    harness.run(go())
    [row] = rows(harness, ArtworkImage)
    assert row.original_storage_key == img.original_storage_key  # kept so it can be found
    assert rows(harness, Artwork)[0].deleted_at is not None


# ---------- application photos ----------

def draft_application(h):
    async def go():
        async with h.session() as s:
            u = User(email=f"{uuid.uuid4().hex}@c.test", full_name="Col")
            s.add(u)
            await s.flush()
            a = ArtistApplication(user_id=u.id, full_name="Meera Rao", phone="98765 43210")
            s.add(a)
            await s.commit()
            return a.id

    return h.run(go())


def with_application(h, app_id, fn):
    async def go():
        async with h.session() as s:
            return await fn(s, await s.get(ArtistApplication, app_id))

    return h.run(go())


def upload_work(h, store, app_id, slot=0):
    return with_application(
        h, app_id,
        lambda s, a: artist_applications.upload_application_work_image(
            s, store, a, slot, make_image_bytes()
        ),
    )


def test_application_photo_replace_and_clear_remove_the_original(harness, store, vault):
    app_id = draft_application(harness)
    first = upload_work(harness, store, app_id)
    assert list(vault.private_objects) == [first.original_storage_key]
    second = upload_work(harness, store, app_id)
    assert list(vault.private_objects) == [second.original_storage_key]
    with_application(
        harness, app_id,
        lambda s, a: artist_applications.clear_application_work(s, a, 0, store),
    )
    assert vault.private_objects == {} and store.objects == {}


def test_failed_application_original_upload_leaves_nothing(harness, store, vault):
    app_id = draft_application(harness)
    vault.fail_private = True
    with pytest.raises(StorageError):
        upload_work(harness, store, app_id)
    assert store.objects == {} and rows(harness, ApplicationWork) == []


def test_approval_shares_the_original_and_image_delete_clears_it(harness, store, vault):
    app_id = draft_application(harness)
    work = upload_work(harness, store, app_id)
    admin = mk_user(harness, is_admin=True)

    async def approve(s, a):
        a.status = ApplicationStatus.submitted
        await s.commit()
        await artist_applications.approve_application(s, a, admin)

    with_application(harness, app_id, approve)
    [image] = rows(harness, ArtworkImage)
    assert image.original_storage_key == work.original_storage_key
    assert image.original_size_bytes == work.original_size_bytes

    async def delete(s, a):
        await svc.delete_image(s, store, image.artwork_id, image.id)

    with_application(harness, app_id, delete)
    assert vault.private_objects == {}
    assert rows(harness, ApplicationWork)[0].original_storage_key is None


def test_rejecting_an_application_removes_originals(harness, store, vault):
    app_id = draft_application(harness)
    upload_work(harness, store, app_id)
    admin = mk_user(harness, is_admin=True)

    async def reject(s, a):
        a.status = ApplicationStatus.submitted
        await s.commit()
        await artist_applications.reject_application(s, a, admin, "no", storage=store)

    with_application(harness, app_id, reject)
    assert vault.private_objects == {}
    assert rows(harness, ApplicationWork)[0].original_storage_key is None


# ---------- backup ----------

def test_backup_includes_originals(harness, store, tmp_path, vault):
    aid = setup_artwork(harness)
    data = make_image_bytes()
    img = add(harness, store, aid, data)

    def fetch(url):
        d, ct = store.objects[url[len(store.base) + 1:]]
        return Fetched(d, ct)

    async def go():
        async with harness.session() as s:
            return await backup_images(
                s, store, LocalDirTarget(tmp_path / "bk"), fetch=fetch
            )

    report = harness.run(go())
    assert report.complete and report.objects_expected == 3 and report.images_scanned == 1
    assert (tmp_path / "bk").joinpath(*img.original_storage_key.split("/")).read_bytes() == data


# ---------- providers ----------

class Uploader:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def upload(self, file, **options):
        if self.error:
            raise RuntimeError(self.error)
        self.calls.append(("upload", file.read(), options))
        return {}

    def destroy(self, public_id, **options):
        self.calls.append(("destroy", public_id, options))
        return {"result": "ok"}


def cloud(uploader, **kw):
    return CloudinaryStorage(
        cloud_name="demo", api_key="k", api_secret="s3cret", key_prefix="staging",
        uploader=uploader, **kw,
    )


def test_cloudinary_original_is_an_authenticated_raw_asset():
    up = Uploader()
    st = cloud(up)
    key = "staging/originals/abc.jpg"
    assert st.put_private(key, b"raw", "image/jpeg") is None  # no URL to leak
    st.delete_private(key)
    (_, data, put), (_, public_id, gone) = up.calls
    assert data == b"raw"
    for opts in (put, gone):
        assert opts["resource_type"] == "raw" and opts["type"] == "authenticated"
    assert put["public_id"] == key == public_id  # raw assets keep the extension
    assert gone["invalidate"] is True


def test_cloudinary_original_is_fetched_over_a_signed_url_that_stays_server_side():
    seen = []

    def opener(url, timeout):
        seen.append(url)
        return io.BytesIO(b"raw-bytes")

    st = cloud(Uploader(), opener=opener)
    assert b"".join(st.open_private("staging/originals/abc.jpg")) == b"raw-bytes"
    assert re.match(
        r"https://res\.cloudinary\.com/demo/raw/authenticated/s--[\w-]+--/.*originals/abc\.jpg$",
        seen[0],
    )
    assert "s3cret" not in seen[0]


def test_cloudinary_download_failure_hides_the_url(caplog):
    def opener(url, timeout):
        raise OSError(url)

    with pytest.raises(StorageError) as e:
        cloud(Uploader(), opener=opener).open_private("staging/originals/abc.jpg")
    assert "s--" not in str(e.value) and "s--" not in caplog.text


def test_cloudinary_plan_size_limit_is_recognised():
    up = Uploader("File size too large. Got 12582912. Maximum is 10485760.")
    with pytest.raises(StorageTooLargeError) as e:
        cloud(up).put_private("staging/originals/a.jpg", b"x", "image/jpeg")
    assert "10 MB" in str(e.value)


class S3Client:
    def __init__(self):
        self.calls = []

    def put_object(self, **kw):
        self.calls.append(("put", kw))

    def delete_object(self, **kw):
        self.calls.append(("delete", kw))


def s3(private_bucket, client):
    return S3Storage(
        bucket="public", public_base_url="https://img.test", key_prefix="staging",
        private_bucket=private_bucket, client=client,
    )


def test_s3_original_goes_to_the_private_bucket_only():
    c = S3Client()
    st = s3("secret-bucket", c)
    st.put_private("staging/originals/a.jpg", b"x", "image/jpeg")
    st.delete_private("staging/originals/a.jpg")
    assert [kw["Bucket"] for _, kw in c.calls] == ["secret-bucket", "secret-bucket"]
    assert "CacheControl" not in c.calls[0][1] and "ACL" not in c.calls[0][1]


@pytest.mark.parametrize("bucket", [None, "public"])
def test_s3_without_a_separate_private_bucket_fails_closed(bucket):
    c = S3Client()
    with pytest.raises(StorageNotConfiguredError):
        s3(bucket, c).put_private("staging/originals/a.jpg", b"x", "image/jpeg")
    assert c.calls == []


# ---------- the setting ----------

def settings_for(monkeypatch, originals, **values):
    for name in (
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET",
        "R2_PUBLIC_BASE_URL", "R2_PRIVATE_BUCKET", "CLOUDINARY_CLOUD_NAME",
        "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET", "STORAGE_BACKEND",
    ):
        monkeypatch.setattr(settings, name, values.get(name))
    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", originals)


R2_ORIGINALS = dict(
    R2_ACCOUNT_ID="acc", R2_ACCESS_KEY_ID="key", R2_SECRET_ACCESS_KEY="sec",
    R2_PRIVATE_BUCKET="originals-private",
)
CLOUD = dict(CLOUDINARY_CLOUD_NAME="demo", CLOUDINARY_API_KEY="k", CLOUDINARY_API_SECRET="s")


def test_r2_originals_need_no_public_bucket_and_do_not_move_display_images(monkeypatch):
    settings_for(monkeypatch, "r2", **R2_ORIGINALS, **CLOUD)
    private = storage_mod.build_private_storage("r2")
    assert private.provider == "r2" and private.private_configured
    assert storage_mod.active_provider() == "cloudinary"
    assert storage_mod.build_storage("r2").configured is False


@pytest.mark.parametrize("missing", list(R2_ORIGINALS))
def test_incomplete_r2_settings_are_not_configured(monkeypatch, missing):
    settings_for(monkeypatch, "r2", **{**R2_ORIGINALS, missing: None}, **CLOUD)
    assert storage_mod.build_private_storage("r2").private_configured is False


def test_private_bucket_that_is_the_public_bucket_is_refused(monkeypatch):
    settings_for(monkeypatch, "r2", **R2_ORIGINALS, R2_BUCKET="originals-private")
    assert storage_mod.build_private_storage("r2").private_configured is False


def unset(monkeypatch):
    """Production before the owner sets anything: originals go with the display images."""
    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", None)


def approve(h, app_id):
    admin = mk_user(h, is_admin=True, email=f"{uuid.uuid4().hex}@admin.test")

    async def go(s, a):
        a.status = ApplicationStatus.submitted
        await s.commit()
        await artist_applications.approve_application(s, a, admin)

    with_application(h, app_id, go)


def test_unset_keeps_originals_with_the_display_provider(harness, store, vault, monkeypatch):
    unset(monkeypatch)
    img = add(harness, store, setup_artwork(harness))
    assert img.original_storage_provider == "cloudinary"
    assert list(store.private_objects) == [img.original_storage_key]
    app_id = draft_application(harness)
    assert upload_work(harness, store, app_id).original_storage_provider == "cloudinary"
    assert vault.private_objects == {}


def test_unset_still_reports_a_refusal_by_the_display_provider(harness, store, monkeypatch):
    unset(monkeypatch)
    store.private_limit = 10
    with pytest.raises(image_processing.ImageTooLargeError):
        add(harness, store, setup_artwork(harness))


def test_r2_originals_lift_the_cloudinary_limit(harness, store, vault):
    store.private_limit = 10
    img = add(harness, store, setup_artwork(harness))
    assert img.original_storage_provider == "r2" and vault.private_objects


def test_mixed_old_cloudinary_and_new_r2_originals(
    harness, store, vault, client, monkeypatch, tmp_path
):
    aid = setup_artwork(harness)
    unset(monkeypatch)
    old_data = make_image_bytes(color=(1, 2, 3))
    old = add(harness, store, aid, old_data)
    app_id = draft_application(harness)
    work = upload_work(harness, store, app_id)  # uploaded before the switch

    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", "r2")
    new_data = make_image_bytes(color=(9, 8, 7))
    new = add(harness, store, aid, new_data)
    approve(harness, app_id)  # approved after the switch
    from_application = next(r for r in rows(harness, ArtworkImage) if r.artwork_id != aid)
    assert from_application.original_storage_provider == "cloudinary"
    assert from_application.original_storage_key == work.original_storage_key
    assert new.original_storage_provider == "r2"

    mk_user(harness, is_admin=True)
    login(client)
    assert client.get(original_url(aid, old.id)).content == old_data
    assert client.get(original_url(aid, new.id)).content == new_data

    def fetch(url):
        d, ct = store.objects[url[len(store.base) + 1:]]
        return Fetched(d, ct)

    async def backup():
        async with harness.session() as s:
            return await backup_images(s, store, LocalDirTarget(tmp_path / "bk"), fetch=fetch)

    report = harness.run(backup())
    assert report.complete and report.objects_expected == 9

    for artwork_id, image in ((aid, old), (aid, new), (from_application.artwork_id, from_application)):
        async def delete():
            async with harness.session() as s:
                await svc.delete_image(s, store, artwork_id, image.id)

        harness.run(delete())
    assert store.private_objects == {} and vault.private_objects == {}


def test_replacing_an_application_photo_after_the_switch_removes_the_old_original(
    harness, store, vault, monkeypatch
):
    app_id = draft_application(harness)
    unset(monkeypatch)
    upload_work(harness, store, app_id)
    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", "r2")
    second = upload_work(harness, store, app_id)
    assert store.private_objects == {}
    assert list(vault.private_objects) == [second.original_storage_key]


def test_existing_originals_survive_a_setting_change(harness, store, vault, client, monkeypatch):
    aid = setup_artwork(harness)
    data = make_image_bytes()
    img = add(harness, store, aid, data)
    mk_user(harness, is_admin=True)
    login(client)
    for value in (None, "cloudinary"):
        monkeypatch.setattr(settings, "ORIGINALS_STORAGE", value)
        assert client.get(original_url(aid, img.id)).content == data

    async def go():
        async with harness.session() as s:
            await svc.delete_image(s, store, aid, img.id)

    harness.run(go())
    assert vault.private_objects == {}


def misconfigured(monkeypatch):
    monkeypatch.setattr(
        storage_mod, "private_storage_for_provider", lambda provider: storage_mod.UnconfiguredStorage()
    )


def test_misconfigured_originals_fail_the_upload_with_a_clear_admin_error(
    harness, store, client, monkeypatch
):
    misconfigured(monkeypatch)
    aid = setup_artwork(harness)
    with pytest.raises(StorageNotConfiguredError) as e:
        add(harness, store, aid)
    assert "R2_PRIVATE_BUCKET" in str(e.value) and "nothing was uploaded" in str(e.value)
    assert store.objects == {} and images(harness, aid) == []

    mk_user(harness, is_admin=True)
    login(client)
    page = client.get(f"/admin/artworks/{aid}/edit").text
    assert "R2_PRIVATE_BUCKET" in page
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    r = client.post(
        f"/admin/artworks/{aid}/images", data={"csrf_token": token},
        files=[("files", ("a.jpg", make_image_bytes(), "image/jpeg"))],
    )
    assert "R2_PRIVATE_BUCKET" in r.text and store.objects == {}


def test_misconfigured_originals_are_reported_by_bulk_upload(harness, store, monkeypatch):
    from app.services import bulk_artworks

    misconfigured(monkeypatch)
    artist = harness.make_artist("Bulk Two")

    async def go():
        async with harness.session() as s:
            return await bulk_artworks.upload_photo(s, store, artist, "a.jpg", make_image_bytes(), set())

    result = harness.run(go())
    assert result.outcome == "failed" and "R2_PRIVATE_BUCKET" in result.message
    assert store.objects == {} and rows(harness, Artwork) == []


def test_unreachable_originals_storage_says_so(harness, store, vault):
    vault.fail_private = True
    with pytest.raises(StorageError) as e:
        add(harness, store, setup_artwork(harness))
    assert "original" in str(e.value) and "nothing was uploaded" in str(e.value)
    assert store.objects == {}


# ---------- with compression of over-limit originals ----------

def cloudinary_limits(store, limit=200_000):
    store.private_max_bytes = store.private_limit = limit


def big_jpeg():
    noise = Image.frombytes("RGB", (900, 600), random.Random(7).randbytes(900 * 600 * 3))
    buf = io.BytesIO()
    noise.save(buf, format="JPEG", quality=100, subsampling=0)
    assert buf.tell() > 200_000
    return buf.getvalue()


def test_r2_originals_are_not_compressed(harness, store, vault):
    cloudinary_limits(store)  # the display provider has a limit; originals do not go there
    data = big_jpeg()
    img = add(harness, store, setup_artwork(harness), data)
    assert img.original_compressed_from_bytes is None and img.original_size_bytes == len(data)
    assert [d for d, _ in vault.private_objects.values()] == [data]

    app_id = draft_application(harness)
    work = with_application(
        harness, app_id,
        lambda s, a: artist_applications.upload_application_work_image(s, store, a, 0, data),
    )
    assert work.original_compressed_from_bytes is None and work.original_size_bytes == len(data)


def test_unset_compresses_and_the_marker_survives_the_switch_to_r2(
    harness, store, client, monkeypatch
):
    unset(monkeypatch)
    cloudinary_limits(store)
    aid = setup_artwork(harness)
    data = big_jpeg()
    img = add(harness, store, aid, data)
    assert img.original_compressed_from_bytes == len(data)

    monkeypatch.setattr(settings, "ORIGINALS_STORAGE", "r2")
    mk_user(harness, is_admin=True)
    login(client)
    assert "Original compressed (was" in client.get(f"/admin/artworks/{aid}/edit").text
    r = client.get(original_url(aid, img.id))
    assert r.content == store.private_objects[img.original_storage_key][0]
    assert "compressed-original-" in r.headers["content-disposition"]
