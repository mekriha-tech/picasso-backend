"""Artist identity (issue #41): populated artist_profile_id, GET/PATCH /me/artist-profile,
PUT /me/artist-profile/photo, and avatar_url on the public artist API.
SQLite stands in for Postgres (no Postgres is reachable in dev)."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.security import create_access_token, get_password_hash
from app.db.session import Base, get_db
from app.main import app
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.refresh_token import RefreshToken
from app.models.user import ArtistStatus, User
from app.services.storage import UnconfiguredStorage, get_image_storage
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage

PROFILE = "/api/v1/me/artist-profile"
PHOTO = "/api/v1/me/artist-profile/photo"
ME = "/api/v1/auth/me"
NOT_ARTIST = "Artist access required"
HTTPS_MSG = "Enter a full web address starting with https://."


@compiles(CITEXT, "sqlite")
def _citext_sqlite(type_, compiler, **kw):
    return "TEXT COLLATE NOCASE"


@compiles(INET, "sqlite")
def _inet_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def h(harness):
    tables = [User.__table__, RefreshToken.__table__]

    async def setup():
        async with harness.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))

    harness.run(setup())
    return harness


@pytest.fixture
def storage():
    return InMemoryStorage()


@pytest.fixture
def api(h, storage):
    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_image_storage] = lambda: storage
    yield TestClient(app)
    app.dependency_overrides.clear()


def mk_artist(h, email="a@x.test", name="Artist One", *, status=ArtistStatus.approved, profile=True,
              active=True, must_change=False, avatar=None, location="Pune"):
    async def go():
        async with h.session() as s:
            u = User(email=email, full_name=name, is_active=active, artist_status=status,
                     must_change_password=must_change, avatar_url=avatar, location=location,
                     password_hash=get_password_hash("x-pass-123"))
            s.add(u)
            await s.flush()
            pid = None
            if profile:
                p = ArtistProfile(user_id=u.id, display_name=name, slug=name.lower().replace(" ", "-"),
                                  primary_medium="Oil", years_practising=3, statement="Hi",
                                  website_url="https://a.example", instagram="@a")
                s.add(p)
                await s.flush()
                pid = p.id
            await s.commit()
            return u.id, pid

    return h.run(go())


def auth(user_id):
    return {"Authorization": f"Bearer {create_access_token(subject=str(user_id))}"}


def profile_row(h, pid):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(ArtistProfile).where(ArtistProfile.id == pid))).scalars().one()

    return h.run(go())


def user_row(h, uid):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(User).where(User.id == uid))).scalars().one()

    return h.run(go())


def put_photo(api, uid, data=None):
    data = make_image_bytes() if data is None else data
    return api.put(PHOTO, files={"file": ("p.jpg", data, "image/jpeg")}, headers=auth(uid))


# ---- GET /auth/me ----

def test_me_returns_artist_profile_id(h, api):
    uid, pid = mk_artist(h)
    assert api.get(ME, headers=auth(uid)).json()["artist_profile_id"] == str(pid)


def test_me_artist_profile_id_null_without_profile(h, api):
    uid, _ = mk_artist(h, status=ArtistStatus.none, profile=False)
    assert api.get(ME, headers=auth(uid)).json()["artist_profile_id"] is None


# ---- artist gate ----

@pytest.mark.parametrize("method", ["get", "patch", "put"])
def test_anonymous_is_401(api, method):
    url = PHOTO if method == "put" else PROFILE
    assert getattr(api, method)(url).status_code == 401


@pytest.mark.parametrize("status", [ArtistStatus.none, ArtistStatus.pending, ArtistStatus.rejected])
def test_non_approved_is_403(h, api, status):
    uid, _ = mk_artist(h, status=status, profile=False)
    r = api.get(PROFILE, headers=auth(uid))
    assert (r.status_code, r.json()["detail"]) == (403, NOT_ARTIST)
    assert api.patch(PROFILE, json={"statement": "x"}, headers=auth(uid)).status_code == 403
    assert put_photo(api, uid).status_code == 403


def test_admin_who_is_not_an_artist_is_403(h, api):
    uid, _ = mk_artist(h, status=ArtistStatus.none, profile=False)
    assert api.get(PROFILE, headers=auth(uid)).status_code == 403


def test_approved_without_profile_is_404(h, api):
    uid, _ = mk_artist(h, profile=False)
    assert api.get(PROFILE, headers=auth(uid)).status_code == 404
    assert api.patch(PROFILE, json={"statement": "x"}, headers=auth(uid)).status_code == 404
    assert put_photo(api, uid).status_code == 404


def test_deactivated_artist_cannot(h, api):
    uid, _ = mk_artist(h, active=False)
    assert api.get(PROFILE, headers=auth(uid)).status_code == 401
    assert api.patch(PROFILE, json={"statement": "x"}, headers=auth(uid)).status_code == 401
    assert put_photo(api, uid).status_code == 401


def test_must_change_password_blocks_all_three(h, api):
    uid, _ = mk_artist(h, must_change=True)
    for r in (
        api.get(PROFILE, headers=auth(uid)),
        api.patch(PROFILE, json={"statement": "x"}, headers=auth(uid)),
        put_photo(api, uid),
    ):
        assert (r.status_code, r.json()["detail"]) == (403, "password_change_required")


def test_gate_dependency_returns_user_and_profile(h):
    from app.api.deps import ApprovedArtist, require_approved_artist  # noqa: F401

    uid, pid = mk_artist(h)

    async def go():
        async with h.session() as s:
            user = (await s.execute(select(User).where(User.id == uid))).scalars().one()
            got = await require_approved_artist(user, s)
            return got.user.id, got.profile.id

    assert h.run(go()) == (uid, pid)


# ---- GET ----

def test_get_profile_shape_and_isolation(h, api):
    uid1, _ = mk_artist(h, "a@x.test", "Artist One", avatar="https://g.example/a.jpg")
    uid2, _ = mk_artist(h, "b@x.test", "Artist Two", location="Delhi")
    r = api.get(PROFILE, headers=auth(uid1))
    assert r.status_code == 200
    assert r.json() == {
        "display_name": "Artist One", "slug": "artist-one", "primary_medium": "Oil",
        "years_practising": 3, "statement": "Hi", "website_url": "https://a.example",
        "instagram": "@a", "location": "Pune", "avatar_url": "https://g.example/a.jpg",
        "cover_image_url": None, "tier": "emerging",
    }
    two = api.get(PROFILE, headers=auth(uid2)).json()
    assert (two["display_name"], two["location"]) == ("Artist Two", "Delhi")


# ---- PATCH ----

def test_patch_updates_only_own_profile(h, api):
    uid1, pid1 = mk_artist(h, "a@x.test", "Artist One")
    uid2, pid2 = mk_artist(h, "b@x.test", "Artist Two")
    r = api.patch(PROFILE, headers=auth(uid1), json={
        "display_name": "  New Name ", "primary_medium": "Acrylic", "years_practising": 9,
        "statement": "New", "website_url": "https://n.example/x", "instagram": "@n",
        "location": "Goa", "slug": "hacked",
    })
    assert r.status_code == 200
    body = r.json()
    assert (body["display_name"], body["slug"], body["location"]) == ("New Name", "artist-one", "Goa")
    p = profile_row(h, pid1)
    assert (p.primary_medium, p.years_practising, p.statement) == ("Acrylic", 9, "New")
    assert user_row(h, uid1).location == "Goa"
    other = profile_row(h, pid2)
    assert (other.display_name, other.primary_medium, other.slug) == ("Artist Two", "Oil", "artist-two")
    assert user_row(h, uid2).location == "Pune"


def test_patch_is_partial_and_null_clears_optionals(h, api):
    uid, pid = mk_artist(h)
    r = api.patch(PROFILE, headers=auth(uid), json={"statement": None, "website_url": ""})
    assert r.status_code == 200
    p = profile_row(h, pid)
    assert (p.statement, p.website_url, p.display_name, p.instagram) == (None, None, "Artist One", "@a")


@pytest.mark.parametrize("payload,field,message", [
    ({"primary_medium": "  "}, "primary_medium", "Tell us your primary medium."),
    ({"primary_medium": None}, "primary_medium", "Tell us your primary medium."),
    ({"display_name": ""}, "display_name", "Tell us your display name."),
    ({"website_url": "http://a.example"}, "website_url", HTTPS_MSG),
    ({"website_url": "https://"}, "website_url", HTTPS_MSG),
    ({"website_url": "javascript:alert(1)"}, "website_url", HTTPS_MSG),
    ({"years_practising": -1}, "years_practising", "Enter a whole number from 0 to 100."),
    ({"years_practising": 101}, "years_practising", "Enter a whole number from 0 to 100."),
    ({"statement": "x" * 5001}, "statement", "This can be at most 5000 characters."),
])
def test_patch_validation(h, api, payload, field, message):
    uid, pid = mk_artist(h)
    r = api.patch(PROFILE, headers=auth(uid), json=payload)
    assert r.status_code == 422
    assert r.json()["detail"] == {field: [message]}
    assert profile_row(h, pid).display_name == "Artist One"


def test_patch_reports_all_errors_and_saves_nothing(h, api):
    uid, pid = mk_artist(h)
    r = api.patch(PROFILE, headers=auth(uid), json={
        "statement": "changed", "website_url": "http://x", "primary_medium": ""})
    assert set(r.json()["detail"]) == {"website_url", "primary_medium"}
    assert profile_row(h, pid).statement == "Hi"


# ---- PUT photo ----

def test_photo_replaces_and_deletes_old_owned_object(h, api, storage):
    old_key = "staging/artists/old.webp"
    storage.objects[old_key] = (b"old", "image/webp")
    uid, _ = mk_artist(h, avatar=storage.public_url(old_key))
    r = put_photo(api, uid)
    assert r.status_code == 200
    url = r.json()["avatar_url"]
    assert url.startswith("https://cdn.example.test/staging/artists/") and url.endswith(".webp")
    assert user_row(h, uid).avatar_url == url
    new_key = url.removeprefix("https://cdn.example.test/")
    assert new_key in storage.objects and old_key not in storage.objects
    assert api.get(PROFILE, headers=auth(uid)).json()["avatar_url"] == url


def test_photo_never_deletes_foreign_objects(h, api, storage):
    google = "https://lh3.googleusercontent.com/a/x"
    other_env = storage.public_url("production/artists/theirs.webp")
    storage.objects["production/artists/theirs.webp"] = (b"x", "image/webp")
    for i, old in enumerate((google, other_env)):
        uid, _ = mk_artist(h, email=f"u{i}@x.test", name=f"Name {i}", avatar=old)
        assert put_photo(api, uid).status_code == 200
    assert storage.deleted == []
    assert "production/artists/theirs.webp" in storage.objects


def test_failed_upload_leaves_old_photo(h, api):
    failing = InMemoryStorage(fail_put_after=0)
    failing.objects["staging/artists/old.webp"] = (b"old", "image/webp")
    app.dependency_overrides[get_image_storage] = lambda: failing
    old = failing.public_url("staging/artists/old.webp")
    uid, _ = mk_artist(h, avatar=old)
    r = put_photo(api, uid)
    assert r.status_code == 502
    assert user_row(h, uid).avatar_url == old
    assert "staging/artists/old.webp" in failing.objects and failing.deleted == []


def test_invalid_image_422_old_photo_kept(h, api, storage):
    uid, _ = mk_artist(h, avatar="https://g.example/a.jpg")
    r = put_photo(api, uid, data=b"not an image")
    assert r.status_code == 422
    assert r.json()["detail"] == "That file is not a valid JPEG, PNG or WebP image."
    assert user_row(h, uid).avatar_url == "https://g.example/a.jpg"
    assert storage.objects == {}


def test_too_large_is_413(h, api, monkeypatch):
    from app.services import image_processing
    monkeypatch.setattr(image_processing, "MAX_UPLOAD_BYTES", 10)
    uid, _ = mk_artist(h)
    r = put_photo(api, uid, data=b"x" * 50)
    assert r.status_code == 413
    assert "too large" in r.json()["detail"]


def test_storage_not_configured_503(h, api):
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    uid, _ = mk_artist(h, avatar="https://g.example/a.jpg")
    r = put_photo(api, uid)
    assert (r.status_code, r.json()["detail"]) == (503, "Image storage is not configured.")
    assert user_row(h, uid).avatar_url == "https://g.example/a.jpg"


def test_photo_isolation_between_artists(h, api):
    uid1, _ = mk_artist(h, "a@x.test", "Artist One")
    uid2, _ = mk_artist(h, "b@x.test", "Artist Two", avatar="https://g.example/b.jpg")
    assert put_photo(api, uid1).status_code == 200
    assert user_row(h, uid2).avatar_url == "https://g.example/b.jpg"


# ---- public API ----

def test_public_api_exposes_avatar_url(h, api):
    uid, pid = mk_artist(h, avatar="https://g.example/a.jpg")
    _, pid2 = mk_artist(h, "b@x.test", "Artist Two")

    async def seed():
        async with h.session() as s:
            for p in (pid, pid2):
                s.add(Artwork(artist_id=p, title="T", slug=f"w-{p.hex[:6]}", year=2020, medium="Oil",
                              status=ArtworkStatus.published, listing_type=ListingType.display))
            await s.commit()

    h.run(seed())
    items = {i["slug"]: i for i in api.get("/api/v1/artists", headers=auth(uid)).json()["items"]}
    assert items["artist-one"]["avatar_url"] == "https://g.example/a.jpg"
    assert items["artist-two"]["avatar_url"] is None
    assert items["artist-one"]["cover_image_url"] is None
    detail = api.get("/api/v1/artists/artist-one", headers=auth(uid)).json()
    assert detail["avatar_url"] == "https://g.example/a.jpg"
    assert api.get("/api/v1/artists/artist-two").json()["avatar_url"] is None
