"""Admin: create an artist (issue #38). HTTP-level tests against the real panel routes, with the
SQLite harness standing in for Postgres and an in-memory fake for object storage."""
import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from asyncpg.exceptions import UniqueViolationError
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.admin_panel.auth import get_session_admin_user
from app.core.security import get_password_hash, hash_token, verify_password
from app.db.session import Base, get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_application import ArtistApplication
from app.models.artist_profile import ArtistProfile
from app.models.refresh_token import RefreshToken
from app.models.user import ArtistStatus, User
from app.services import artist_admin, artist_avatar, image_processing
from app.services.storage import UnconfiguredStorage, get_image_storage
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage


@compiles(CITEXT, "sqlite")
def _citext_sqlite(type_, compiler, **kw):
    return "TEXT COLLATE NOCASE"


@compiles(INET, "sqlite")
def _inet_sqlite(type_, compiler, **kw):
    return "TEXT"


PW_RE = re.compile(r'id="temp-password"[^>]*>([^<]+)<')


class Panel:
    def __init__(self, client, h, storage):
        self.c, self.h, self.storage = client, h, storage

    def token(self):
        html = self.c.get("/admin/artists/new").text
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    def post(self, path, data=None, files=None, token=True):
        data = dict(data or {})
        if token is True:
            data["csrf_token"] = self.token()
        return self.c.post(path, data=data, files=files, follow_redirects=False)

    def values(self, **over):
        v = {
            "email": "frost@example.test", "full_name": "Elena Frost",
            "display_name": "Elena Frost", "primary_medium": "Oil on canvas",
            "years_practising": "12", "statement": "Light and cold.",
            "website_url": "https://elenafrost.example.test", "instagram": "@elenafrost",
            "location": "Pune",
        }
        v.update(over)
        return v

    def create(self, photo=None, **over):
        files = {"photo": ("p.jpg", photo, "image/jpeg")} if photo else None
        return self.post("/admin/artists/new", self.values(**over), files=files)

    def rows(self, model, *where):
        async def go():
            async with self.h.session() as s:
                return (await s.execute(select(model).where(*where))).scalars().all()

        return self.h.run(go())

    def user(self, email):
        return self.rows(User, User.email == email)[0]


def temp_password(r):
    m = PW_RE.search(r.text)
    assert m, r.text
    return m.group(1).strip()


@pytest.fixture
def h(harness):
    tables = [
        User.__table__, RefreshToken.__table__, AdminAuditLog.__table__,
        ArtistApplication.__table__,
    ]

    async def setup():
        async with harness.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))

    harness.run(setup())
    return harness


@pytest.fixture
def admin_user(h):
    async def go():
        async with h.session() as s:
            u = User(email="boss@example.test", full_name="Boss", is_admin=True,
                     password_hash=get_password_hash("admin-pass"))
            s.add(u)
            await s.commit()
            return u

    return h.run(go())


@pytest.fixture
def panel(h, admin_user):
    storage = InMemoryStorage()

    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = lambda: admin_user
    app.dependency_overrides[get_image_storage] = lambda: storage
    yield Panel(TestClient(app), h, storage)
    app.dependency_overrides.clear()


def mk_user(h, email, *, active=True, artist=False, password="old-pass-123", **extra):
    async def go():
        async with h.session() as s:
            u = User(email=email, full_name=email.split("@")[0], is_active=active,
                     password_hash=get_password_hash(password),
                     artist_status=ArtistStatus.approved if artist else ArtistStatus.none, **extra)
            s.add(u)
            await s.flush()
            if artist:
                s.add(ArtistProfile(user_id=u.id, display_name="Existing", slug="existing",
                                    primary_medium="Ink"))
            await s.commit()
            return u

    return h.run(go())


# ---------- password generator ----------

LOOKALIKES = set("0O1lI|oi")


def test_generated_password_is_long_random_and_unambiguous():
    seen = set()
    for _ in range(200):
        p = artist_admin.generate_temporary_password()
        assert len(p) >= 16
        assert not (set(p) & LOOKALIKES)
        assert p.isalnum()
        seen.add(p)
    assert len(seen) == 200


def test_password_generator_uses_secrets(monkeypatch):
    calls = []
    real = artist_admin.secrets.choice
    monkeypatch.setattr(artist_admin.secrets, "choice", lambda s: calls.append(1) or real(s))
    artist_admin.generate_temporary_password()
    assert len(calls) >= 16


# ---------- access control ----------

PAGES = [
    ("get", "/admin/artists"),
    ("get", "/admin/artists/new"),
    ("post", "/admin/artists/new"),
    ("post", "/admin/artists/attach"),
    ("post", f"/admin/users/{uuid.uuid4()}/reissue-password"),
]


def assert_bounced(method, r, path):
    # GETs redirect to login. POSTs without a session have no CSRF token, so the CSRF guard
    # (which runs first, as on every panel route) answers 403; either way nothing is executed.
    if method == "get":
        assert r.status_code == 303 and r.headers["location"] == "/admin/login", path
    else:
        assert r.status_code in (303, 403), path


def test_logged_out_cannot_reach_any_artist_route(h):
    app.dependency_overrides.clear()

    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    c = TestClient(app)
    for method, path in PAGES:
        r = getattr(c, method)(path, follow_redirects=False)
        assert_bounced(method, r, path)
    app.dependency_overrides.clear()


def test_non_admin_session_is_rejected(h, admin_user):
    """The auth dependency every artist route uses turns away a session whose user is not an
    admin (here: demoted after logging in), and clears it."""
    from types import SimpleNamespace

    from app.admin_panel.auth import AdminAuthRequired

    async def demote_and_check():
        async with h.session() as s:
            u = (await s.execute(select(User).where(User.id == admin_user.id))).scalars().one()
            u.is_admin = False
            await s.commit()
            request = SimpleNamespace(session={"admin_user_id": admin_user.id})
            with pytest.raises(AdminAuthRequired):
                await get_session_admin_user(request, s)
            assert request.session == {}

    h.run(demote_and_check())


def test_missing_or_wrong_csrf_is_rejected_everywhere(panel):
    uid = uuid.uuid4()
    for path in ("/admin/artists/new", "/admin/artists/attach", f"/admin/users/{uid}/reissue-password"):
        assert panel.post(path, panel.values(), token=False).status_code == 403
        assert panel.post(path, {**panel.values(), "csrf_token": "nope"}, token=False).status_code == 403
    assert panel.rows(User, User.email == "frost@example.test") == []


# ---------- create: success ----------

def test_create_success_is_atomic_and_complete(panel):
    photo = make_image_bytes(exif=True)
    r = panel.create(photo=photo)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    password = temp_password(r)
    assert len(password) >= 16

    u = panel.user("frost@example.test")
    assert u.full_name == "Elena Frost" and u.location == "Pune"
    assert u.artist_status == ArtistStatus.approved
    assert u.is_active and not u.is_admin
    assert u.must_change_password is True
    assert u.password_hash and u.password_hash != password
    assert u.password_hash.startswith("$argon2")
    assert verify_password(password, u.password_hash)

    p = panel.rows(ArtistProfile, ArtistProfile.user_id == u.id)[0]
    assert p.display_name == "Elena Frost" and p.slug == "elena-frost"
    assert p.primary_medium == "Oil on canvas" and p.years_practising == 12
    assert p.statement == "Light and cold." and p.instagram == "@elenafrost"
    assert p.website_url == "https://elenafrost.example.test"
    assert p.approved_at is not None

    # photo: one object under <environment>/artists/, avatar_url points at it
    assert len(panel.storage.objects) == 1
    key = next(iter(panel.storage.objects))
    assert re.fullmatch(r"staging/artists/[0-9a-f]{32}\.webp", key)
    assert u.avatar_url == panel.storage.public_url(key)
    assert panel.storage.objects[key][1] == "image/webp"
    assert b"SecretCameraMaker" not in panel.storage.objects[key][0]


def test_create_without_photo_works_when_storage_unconfigured(panel):
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    r = panel.create()
    assert r.status_code == 200
    assert panel.user("frost@example.test").avatar_url is None
    assert panel.storage.objects == {}


def test_optional_fields_may_be_blank(panel):
    r = panel.create(years_practising="", statement="", website_url="", instagram="", location="")
    assert r.status_code == 200
    p = panel.rows(ArtistProfile)[0]
    assert p.years_practising is None and p.website_url is None and p.statement is None


def test_email_is_normalised_and_slug_is_collision_safe(panel):
    assert panel.create(email="  A@Example.test ", display_name="Elena Frost").status_code == 200
    assert panel.create(email="b@example.test", display_name="Elena Frost").status_code == 200
    slugs = sorted(p.slug for p in panel.rows(ArtistProfile))
    assert slugs == ["elena-frost", "elena-frost-2"]
    assert panel.user("a@example.test")


# ---------- create: refusals create nothing ----------

def assert_nothing_created(panel):
    assert panel.rows(User, User.email == "frost@example.test") == []
    assert panel.rows(ArtistProfile) == []
    assert panel.storage.objects == {}


@pytest.mark.parametrize("field", ["email", "full_name", "display_name", "primary_medium"])
def test_required_fields(panel, field):
    r = panel.create(**{field: "   "})
    assert r.status_code == 422
    assert "field-error" in r.text
    assert_nothing_created(panel)


def test_validation_failure_keeps_entered_values_and_never_a_password(panel):
    r = panel.create(display_name="", statement="Keep this text")
    assert r.status_code == 422
    assert "Keep this text" in r.text
    assert "temp-password" not in r.text


@pytest.mark.parametrize("url", ["http://x.example.test", "javascript:alert(1)", "https://", "elena.com", "ftp://x.test"])
def test_bad_website_scheme(panel, url):
    r = panel.create(website_url=url)
    assert r.status_code == 422
    assert "https://" in r.text
    assert_nothing_created(panel)


@pytest.mark.parametrize("years", ["abc", "-1", "101", "3.5"])
def test_bad_years(panel, years):
    assert panel.create(years_practising=years).status_code == 422
    assert_nothing_created(panel)


def test_bad_email(panel):
    assert panel.create(email="not-an-email").status_code == 422
    assert_nothing_created(panel)


def test_invalid_image(panel):
    r = panel.create(photo=b"this is not an image")
    assert r.status_code == 422
    assert image_processing.INVALID_IMAGE_MESSAGE in r.text
    assert_nothing_created(panel)


def test_oversize_image(panel, monkeypatch):
    monkeypatch.setattr(image_processing, "MAX_UPLOAD_BYTES", 1000)
    r = panel.create(photo=make_image_bytes(size=(600, 600)))
    assert r.status_code == 422
    assert "too large" in r.text
    assert_nothing_created(panel)


def test_storage_not_configured_with_photo(panel):
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    r = panel.create(photo=make_image_bytes())
    assert r.status_code == 503
    assert "Image storage is not configured on this server." in r.text
    assert_nothing_created(panel)


def test_storage_failure_creates_nothing(panel):
    app.dependency_overrides[get_image_storage] = lambda: InMemoryStorage(fail_put_after=0)
    r = panel.create(photo=make_image_bytes())
    assert r.status_code == 502
    assert "Could not store the image." in r.text
    assert panel.rows(User, User.email == "frost@example.test") == []
    assert panel.rows(ArtistProfile) == []


def test_duplicate_email_other_case_for_existing_artist_is_refused(panel, h):
    mk_user(h, "Frost@Example.test", artist=True)
    r = panel.create(email="FROST@example.TEST", photo=make_image_bytes())
    assert r.status_code == 422
    assert "already has an artist profile" in r.text
    assert len(panel.rows(User)) == 2 and len(panel.rows(ArtistProfile)) == 1  # admin + existing
    assert panel.storage.objects == {}


def test_db_failure_after_upload_deletes_uploaded_objects_and_rolls_back(panel, monkeypatch):
    async def boom(self):
        raise RuntimeError("db down")

    monkeypatch.setattr(AsyncSession, "commit", boom)
    client = TestClient(app, raise_server_exceptions=False)
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin/artists/new").text).group(1)
    r = client.post(
        "/admin/artists/new", data={**panel.values(), "csrf_token": token},
        files={"photo": ("p.jpg", make_image_bytes(), "image/jpeg")}, follow_redirects=False,
    )
    assert r.status_code == 500
    assert panel.storage.objects == {}
    assert len(panel.storage.deleted) == 1 and panel.storage.deleted[0].startswith("staging/artists/")
    monkeypatch.undo()
    assert panel.rows(User, User.email == "frost@example.test") == []
    assert panel.rows(ArtistProfile) == []
    assert panel.rows(AdminAuditLog) == []


# ---------- create: database constraint errors ----------

def fail_inserts(h, table):
    """Any insert into `table` raises an IntegrityError that has nothing to do with slugs."""
    async def go():
        async with h.engine.begin() as conn:
            await conn.execute(text(
                f"CREATE TRIGGER fail_{table} BEFORE INSERT ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END"
            ))

    h.run(go())


def slugs_from(monkeypatch, *forced):
    """The first calls return `forced`, as if another request took the slug after our SELECT."""
    queue, real = list(forced), artist_admin.generate_unique_slug
    monkeypatch.setattr(
        artist_admin, "generate_unique_slug",
        lambda base, taken: queue.pop(0) if queue else real(base, taken),
    )


@pytest.mark.parametrize("table", ["users", "artist_profiles"])
def test_other_integrity_error_is_not_reported_as_a_slug_clash(panel, table):
    fail_inserts(panel.h, table)
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        panel.create(photo=make_image_bytes())
    assert_nothing_created(panel)


def test_integrity_error_after_upload_deletes_the_photo_and_reraises(panel):
    fail_inserts(panel.h, "admin_audit_log")  # flushed at commit, after the upload
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        panel.create(photo=make_image_bytes())
    assert len(panel.storage.deleted) == 1
    assert_nothing_created(panel)


def test_slug_race_is_retried(panel, monkeypatch):
    mk_user(panel.h, "other@example.test", artist=True)  # holds the slug "existing"
    slugs_from(monkeypatch, "existing")
    r = panel.create(photo=make_image_bytes())
    assert r.status_code == 200, r.text
    user = panel.user("frost@example.test")
    assert panel.rows(ArtistProfile, ArtistProfile.user_id == user.id)[0].slug == "elena-frost"
    assert user.avatar_url


def test_attach_slug_race_is_retried(panel, monkeypatch):
    mk_user(panel.h, "other@example.test", artist=True)
    buyer = mk_user(panel.h, "frost@example.test")
    slugs_from(monkeypatch, "existing")
    r = panel.post("/admin/artists/attach", panel.values())
    assert r.status_code == 200, r.text
    assert panel.rows(ArtistProfile, ArtistProfile.user_id == buyer.id)[0].slug == "elena-frost"


def test_slug_that_never_frees_up_gives_up_cleanly(panel, monkeypatch):
    mk_user(panel.h, "other@example.test", artist=True)
    slugs_from(monkeypatch, "existing", "existing", "existing")
    r = panel.create(photo=make_image_bytes())
    assert r.status_code == 422
    assert "Could not allocate a unique profile address" in r.text
    assert panel.rows(User, User.email == "frost@example.test") == []
    assert panel.storage.objects == {}


@pytest.mark.parametrize("is_artist, status, copy", [
    (True, 422, "already has an artist profile"),
    (False, 200, 'action="/admin/artists/attach"'),
])
def test_duplicate_email_race(panel, monkeypatch, is_artist, status, copy):
    mk_user(panel.h, "frost@example.test", artist=is_artist)
    real, calls = artist_admin._find_user, []

    async def not_there_yet(db, email):
        calls.append(email)
        return None if len(calls) == 1 else await real(db, email)

    monkeypatch.setattr(artist_admin, "_find_user", not_there_yet)
    r = panel.create(photo=make_image_bytes())
    assert r.status_code == status
    assert copy in r.text
    assert len(panel.rows(User, User.email == "frost@example.test")) == 1
    assert panel.storage.objects == {}


@pytest.mark.parametrize("constraint, expected", [
    ("artist_profiles_slug_key", True),
    ("artist_profiles_user_id_key", False),
    ("artist_profiles_user_id_fkey", False),
])
def test_slug_conflict_detection_on_postgres(constraint, expected):
    """SQLAlchemy's asyncpg adapter keeps the driver error, with its constraint name, as the
    cause of `exc.orig`."""
    driver_error = UniqueViolationError.new({"n": constraint, "C": "23505", "M": "violation"})
    orig = Exception("wrapped")
    orig.__cause__ = driver_error
    assert artist_admin._is_slug_conflict(IntegrityError("INSERT", {}, orig)) is expected


# ---------- temporary password never leaks ----------

def test_temp_password_not_in_logs_audit_or_later_renders(panel, caplog):
    caplog.set_level(logging.DEBUG)
    r = panel.create(photo=make_image_bytes())
    password = temp_password(r)
    u = panel.user("frost@example.test")

    assert password not in caplog.text
    for row in panel.rows(AdminAuditLog):
        assert password not in repr(vars(row))
    assert password not in (u.password_hash or "")

    pages = [
        "/admin/artists", "/admin/artists/new", f"/admin/users/{u.id}", "/admin/users",
        f"/admin/users/{u.id}/confirm/deactivate",
    ]
    for page in pages:
        body = panel.c.get(page).text
        assert password not in body, page
        assert "temp-password" not in body, page
    assert password not in panel.c.get(f"/admin/users/{u.id}?notice=x").text


def test_result_page_is_never_cacheable_and_explains_handover(panel):
    r = panel.create()
    assert r.headers["cache-control"] == "no-store"
    assert "once" in r.text.lower()
    assert "personally" in r.text.lower()
    assert "frost@example.test" in r.text


def test_login_with_temp_password_works_and_flag_is_set(panel):
    password = temp_password(panel.create())
    c = TestClient(app)
    ok = c.post("/api/v1/auth/login", json={"email": "FROST@example.test", "password": password})
    assert ok.status_code == 200, ok.text
    assert ok.json()["user"]["must_change_password"] is True
    bad = c.post("/api/v1/auth/login", json={"email": "frost@example.test", "password": password + "x"})
    assert bad.status_code == 401


def test_audit_row_records_who_and_what(panel, admin_user):
    panel.create()
    rows = panel.rows(AdminAuditLog)
    assert len(rows) == 1
    row = rows[0]
    assert row.action == "artist_created"
    assert row.actor_id == admin_user.id and row.actor_email == "boss@example.test"
    assert row.target_email == "frost@example.test"
    assert row.target_user_id == panel.user("frost@example.test").id


# ---------- existing buyer account ----------

def test_existing_buyer_gets_confirmation_page_and_nothing_changes(panel, h):
    buyer = mk_user(h, "Frost@Example.test")
    r = panel.create(email="frost@EXAMPLE.test")
    assert r.status_code == 200
    assert "already has an account" in r.text
    assert 'action="/admin/artists/attach"' in r.text
    assert 'value="Light and cold."' in r.text or "Light and cold." in r.text
    assert "temp-password" not in r.text
    assert panel.rows(ArtistProfile) == []
    u = panel.rows(User, User.id == buyer.id)[0]
    assert u.artist_status == ArtistStatus.none and u.password_hash == buyer.password_hash


def test_attach_keeps_password_and_does_not_force_change(panel, h):
    buyer = mk_user(h, "frost@example.test", avatar_url="https://old.example.test/a.png", location="Goa")
    r = panel.post("/admin/artists/attach", panel.values())
    assert r.status_code == 200
    assert "temp-password" not in r.text
    assert r.headers["cache-control"] == "no-store"
    u = panel.rows(User, User.id == buyer.id)[0]
    assert u.password_hash == buyer.password_hash
    assert u.must_change_password is False
    assert u.artist_status == ArtistStatus.approved
    assert u.avatar_url == "https://old.example.test/a.png"  # untouched without a new photo
    assert u.location == "Goa"
    assert u.full_name == buyer.full_name
    p = panel.rows(ArtistProfile, ArtistProfile.user_id == buyer.id)[0]
    assert p.display_name == "Elena Frost" and p.slug == "elena-frost"
    row = panel.rows(AdminAuditLog)[0]
    assert row.action == "artist_profile_attached" and row.target_user_id == buyer.id


def test_attach_with_photo_sets_avatar(panel, h):
    mk_user(h, "frost@example.test")
    r = panel.post("/admin/artists/attach", panel.values(),
                   files={"photo": ("p.jpg", make_image_bytes(), "image/jpeg")})
    assert r.status_code == 200
    key = next(iter(panel.storage.objects))
    assert panel.user("frost@example.test").avatar_url == panel.storage.public_url(key)


def test_attach_refused_for_account_with_profile(panel, h):
    mk_user(h, "frost@example.test", artist=True)
    r = panel.post("/admin/artists/attach", panel.values())
    assert r.status_code == 422 and "already has an artist profile" in r.text
    assert len(panel.rows(ArtistProfile)) == 1


def test_attach_refused_for_unknown_deactivated_or_open_application(panel, h):
    assert panel.post("/admin/artists/attach", panel.values()).status_code == 422  # no account
    mk_user(h, "frost@example.test", active=False)
    r = panel.post("/admin/artists/attach", panel.values())
    assert r.status_code == 422 and "deactivated" in r.text
    assert panel.rows(ArtistProfile) == []

    other = mk_user(h, "applicant@example.test")

    async def apply():
        async with h.session() as s:
            s.add(ArtistApplication(user_id=other.id, full_name="x", location="y",
                                    primary_medium="z", status="submitted"))
            await s.commit()

    h.run(apply())
    r = panel.post("/admin/artists/attach", panel.values(email="applicant@example.test"))
    assert r.status_code == 422 and "application" in r.text.lower()
    assert panel.rows(ArtistProfile) == []


# ---------- reissue ----------

def add_tokens(h, user_id, n=2):
    async def go():
        async with h.session() as s:
            for i in range(n):
                s.add(RefreshToken(
                    user_id=user_id, token_hash=hash_token(f"t{i}{user_id}"), family_id=uuid.uuid4(),
                    expires_at=datetime.now(timezone.utc) + timedelta(days=7),
                ))
            await s.commit()

    h.run(go())


def test_reissue_sets_new_password_flag_and_revokes_all_sessions(panel, h):
    artist = mk_user(h, "frost@example.test", artist=True, password="old-pass-123")
    add_tokens(h, artist.id, 3)
    r = panel.post(f"/admin/users/{artist.id}/reissue-password")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    password = temp_password(r)
    assert len(password) >= 16

    u = panel.rows(User, User.id == artist.id)[0]
    assert u.must_change_password is True
    assert verify_password(password, u.password_hash)
    assert not verify_password("old-pass-123", u.password_hash)
    tokens = panel.rows(RefreshToken, RefreshToken.user_id == artist.id)
    assert len(tokens) == 3 and all(t.revoked_at is not None for t in tokens)
    assert {t.revoked_reason for t in tokens} == {"password_reissued"}

    row = panel.rows(AdminAuditLog)[0]
    assert row.action == "temp_password_reissued" and row.target_user_id == artist.id
    assert password not in repr(vars(row))

    # the new password logs in; the old one no longer does
    c = TestClient(app)
    assert c.post("/api/v1/auth/login", json={"email": "frost@example.test", "password": password}).status_code == 200
    assert c.post("/api/v1/auth/login", json={"email": "frost@example.test", "password": "old-pass-123"}).status_code == 401


def test_reissue_not_for_non_artist_self_or_unknown(panel, h, admin_user):
    plain = mk_user(h, "buyer@example.test")
    r = panel.post(f"/admin/users/{plain.id}/reissue-password")
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert panel.rows(User, User.id == plain.id)[0].password_hash == plain.password_hash
    assert panel.rows(AdminAuditLog) == []

    r = panel.post(f"/admin/users/{uuid.uuid4()}/reissue-password")
    assert r.status_code == 303 and "error=" in r.headers["location"]

    # an admin who is also an artist cannot reissue their own password
    async def make_self_artist():
        async with h.session() as s:
            s.add(ArtistProfile(user_id=admin_user.id, display_name="B", slug="b", primary_medium="x"))
            await s.commit()

    h.run(make_self_artist())
    r = panel.post(f"/admin/users/{admin_user.id}/reissue-password")
    assert r.status_code == 303 and "error=" in r.headers["location"]


def test_reissue_button_only_for_artist_accounts(panel, h):
    artist = mk_user(h, "frost@example.test", artist=True)
    buyer = mk_user(h, "buyer@example.test")
    assert f'/admin/users/{artist.id}/reissue-password' in panel.c.get(f"/admin/users/{artist.id}").text
    assert 'reissue-password' not in panel.c.get(f"/admin/users/{buyer.id}").text


# ---------- list page, nav ----------

def test_artists_list_links_to_artworks_and_bulk_upload(panel, h):
    artist = mk_user(h, "frost@example.test", artist=True)
    profile = panel.rows(ArtistProfile)[0]
    html = panel.c.get("/admin/artists").text
    assert "Existing" in html and "frost@example.test" in html
    assert f"/admin/artworks/new?artist_id={profile.id}" in html
    assert f"/admin/artists/{profile.id}/bulk-artworks" in html
    assert 'href="/admin/artists/new"' in html
    assert str(artist.id) in html  # link to the user page (reissue lives there)


@pytest.mark.parametrize("page", ["/admin/artists", "/admin/artworks", "/admin/users", "/admin/applications", "/admin/exhibitions"])
def test_nav_has_artists_link(panel, page):
    assert 'href="/admin/artists"' in panel.c.get(page).text


def test_artwork_form_preselects_artist_from_query(panel):
    pid = panel.h.make_artist("Elena Frost")
    html = panel.c.get(f"/admin/artworks/new?artist_id={pid}").text
    assert re.search(rf'<option value="{pid}"\s+selected', html)


# ---------- reusable avatar service (issue #41 reuses it) ----------

def test_store_artist_avatar_replaces_and_deletes_only_own_previous_object(h):
    storage = InMemoryStorage()
    user = mk_user(h, "a@example.test")

    async def go():
        async with h.session() as s:
            u = (await s.execute(select(User).where(User.id == user.id))).scalars().one()
            first = await artist_avatar.store_artist_avatar(s, storage, u, make_image_bytes())
            second = await artist_avatar.store_artist_avatar(s, storage, u, make_image_bytes(color=(1, 2, 3)))
            return u, first, second

    u, first, second = h.run(go())
    assert first != second and u.avatar_url == second
    assert len(storage.objects) == 1
    assert storage.deleted == [first.removeprefix("https://cdn.example.test/")]


def test_store_artist_avatar_leaves_foreign_previous_url_alone(h):
    storage = InMemoryStorage()
    user = mk_user(h, "a@example.test", avatar_url="https://lh3.googleusercontent.com/abc")
    elsewhere = mk_user(h, "b@example.test", avatar_url="https://cdn.example.test/staging/artworks/x.webp")

    async def go(uid):
        async with h.session() as s:
            u = (await s.execute(select(User).where(User.id == uid))).scalars().one()
            await artist_avatar.store_artist_avatar(s, storage, u, make_image_bytes())

    h.run(go(user.id))
    h.run(go(elsewhere.id))
    assert storage.deleted == []  # external URL and non-avatar key: never touched


def test_store_artist_avatar_invalid_image_changes_nothing(h):
    storage = InMemoryStorage()
    user = mk_user(h, "a@example.test", avatar_url="https://old.example.test/a.png")

    async def go():
        async with h.session() as s:
            u = (await s.execute(select(User).where(User.id == user.id))).scalars().one()
            await artist_avatar.store_artist_avatar(s, storage, u, b"junk")

    with pytest.raises(image_processing.InvalidImageError):
        h.run(go())
    assert storage.objects == {} and storage.deleted == []

    async def avatar():
        async with h.session() as s:
            return (await s.execute(select(User.avatar_url).where(User.id == user.id))).scalar_one()

    assert h.run(avatar()) == "https://old.example.test/a.png"
