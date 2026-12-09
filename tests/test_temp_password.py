"""Temporary-password flow (issue #40): must_change_password enforcement and
POST /auth/password/change. SQLite stands in for Postgres, so SELECT ... FOR UPDATE is a
no-op here; the lock is asserted on the compiled Postgres SQL instead (see the last tests)."""
import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.security import get_password_hash, hash_token, verify_password
from app.db.session import Base, get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_application import ArtistApplication
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services import password_change as svc

TEMP = "temp-pass-1"
NEW = "brand-new-pass-9"
URL = "/api/v1/auth/password/change"


@compiles(CITEXT, "sqlite")
def _citext_sqlite(type_, compiler, **kw):
    return "TEXT COLLATE NOCASE"


@compiles(INET, "sqlite")
def _inet_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def h(harness):
    tables = [User.__table__, RefreshToken.__table__, AdminAuditLog.__table__, ArtistApplication.__table__]

    async def setup():
        async with harness.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))

    harness.run(setup())
    return harness


@pytest.fixture
def api(h):
    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    yield TestClient(app)
    app.dependency_overrides.clear()


def mk_user(h, email="a@x.test", *, password=TEMP, must_change=True, active=True, admin=False):
    async def go():
        async with h.session() as s:
            u = User(
                email=email, full_name="A", is_admin=admin, is_active=active,
                password_hash=get_password_hash(password) if password else None,
                must_change_password=must_change,
            )
            s.add(u)
            await s.commit()
            return u

    return h.run(go())


def fetch(h, model, *where):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(model).where(*where))).scalars().all()

    return h.run(go())


def login(api, email="a@x.test", password=TEMP):
    r = api.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r


def auth(r):
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def change(api, r, current=TEMP, new=NEW):
    return api.post(URL, json={"current_password": current, "new_password": new}, headers=auth(r))


# ---------- flag exposure ----------

def test_login_and_me_expose_flag(h, api):
    mk_user(h)
    r = login(api)
    assert r.json()["user"]["must_change_password"] is True
    assert api.get("/api/v1/auth/me", headers=auth(r)).json()["must_change_password"] is True


def test_register_user_object_has_flag_false(h, api):
    r = api.post("/api/v1/auth/register", json={"email": "n@x.test", "password": "pw-12345", "full_name": "N"})
    assert r.status_code == 201 and r.json()["user"]["must_change_password"] is False


def test_temp_password_login_is_like_any_login(h, api):
    mk_user(h)
    mk_user(h, "ok@x.test", must_change=False)
    bad_temp = api.post("/api/v1/auth/login", json={"email": "a@x.test", "password": "nope"})
    bad_plain = api.post("/api/v1/auth/login", json={"email": "ok@x.test", "password": "nope"})
    unknown = api.post("/api/v1/auth/login", json={"email": "zz@x.test", "password": "nope"})
    assert bad_temp.status_code == bad_plain.status_code == unknown.status_code == 401
    assert bad_temp.json() == bad_plain.json() == unknown.json() == {"detail": "Invalid email or password"}
    assert login(api).cookies.get("refresh_token")


# ---------- enforcement (shared get_current_user path) ----------

def test_flagged_user_blocked_everywhere_except_allow_list(h, api):
    mk_user(h, admin=True)
    r = login(api)
    hdr = auth(r)
    blocked = [
        ("GET", "/api/v1/me/artist-application"),
        ("POST", "/api/v1/auth/logout-all"),
        ("GET", "/api/v1/auth/sessions"),
        ("DELETE", f"/api/v1/auth/sessions/{uuid.uuid4()}"),
        ("GET", "/api/v1/admin/applications"),
        ("GET", "/api/v1/artworks"),  # optional-auth route also goes through the shared path
    ]
    for method, path in blocked:
        resp = api.request(method, path, headers=hdr)
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json() == {"detail": "password_change_required"}, (method, path)
    assert api.get("/api/v1/auth/me", headers=hdr).status_code == 200
    # anonymous requests are unaffected
    assert api.get("/api/v1/me/artist-application").status_code == 401


def test_allow_list_is_method_and_path_exact():
    from app.api.deps import PASSWORD_CHANGE_ALLOWED
    assert PASSWORD_CHANGE_ALLOWED == {
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/password/change"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/auth/refresh"),
    }


def test_logout_and_refresh_work_while_flagged(h, api):
    mk_user(h)
    login(api)
    # /auth/refresh is not exercised over HTTP here: its expiry comparison needs tz-aware
    # datetimes that SQLite does not round-trip. It never goes through get_current_user.
    assert api.post("/api/v1/auth/logout").status_code == 200


def test_unflagged_user_unaffected(h, api):
    mk_user(h, must_change=False)
    r = login(api)
    assert api.get("/api/v1/me/artist-application", headers=auth(r)).status_code == 404
    assert api.get("/api/v1/auth/sessions", headers=auth(r)).status_code == 200


# ---------- change password ----------

def test_change_success_clears_flag_unblocks_and_returns_login_shape(h, api):
    mk_user(h)
    r = login(api)
    assert api.get("/api/v1/me/artist-application", headers=auth(r)).status_code == 403
    c = change(api, r)
    assert c.status_code == 200, c.text
    body = c.json()
    assert body["token_type"] == "bearer" and body["access_token"]
    assert body["user"]["must_change_password"] is False and body["user"]["email"] == "a@x.test"
    assert c.cookies.get("refresh_token")
    new_hdr = {"Authorization": f"Bearer {body['access_token']}"}
    assert api.get("/api/v1/me/artist-application", headers=new_hdr).status_code == 404
    assert api.get("/api/v1/auth/me", headers=new_hdr).json()["must_change_password"] is False
    u = fetch(h, User)[0]
    assert verify_password(NEW, u.password_hash) and not verify_password(TEMP, u.password_hash)
    login(api, password=NEW)
    assert api.post("/api/v1/auth/login", json={"email": "a@x.test", "password": TEMP}).status_code == 401


def test_admin_endpoints_work_after_change(h, api):
    mk_user(h, admin=True)
    r = login(api)
    assert api.get("/api/v1/admin/applications", headers=auth(r)).status_code == 403
    c = change(api, r)
    hdr = {"Authorization": f"Bearer {c.json()['access_token']}"}
    assert api.get("/api/v1/admin/applications", headers=hdr).status_code == 200


def test_change_also_works_for_unflagged_user(h, api):
    mk_user(h, must_change=False)
    assert change(api, login(api)).status_code == 200


def test_wrong_current_password(h, api):
    mk_user(h)
    r = login(api)
    c = change(api, r, current="wrong")
    assert c.status_code == 400 and c.json() == {"detail": "Current password is incorrect"}
    assert fetch(h, User)[0].must_change_password is True


def test_weak_new_password_is_422(h, api):
    mk_user(h)
    r = login(api)
    c = change(api, r, new="")
    assert c.status_code == 422 and isinstance(c.json()["detail"], str)
    assert fetch(h, User)[0].must_change_password is True


TOO_SHORT = {"detail": "Password must be at least 8 characters"}
TOO_LONG = {"detail": "Password must be at most 128 characters"}
EMPTY = {"detail": "Password must not be empty"}


@pytest.mark.parametrize(
    "pw,expected",
    [("", EMPTY), ("a" * 7, TOO_SHORT), ("a" * 129, TOO_LONG)],
)
def test_change_password_policy_rejects(h, api, pw, expected):
    mk_user(h)
    r = login(api)
    c = change(api, r, new=pw)
    assert c.status_code == 422 and c.json() == expected
    assert fetch(h, User)[0].must_change_password is True


@pytest.mark.parametrize("n", [8, 128])
def test_change_password_policy_boundaries_accepted(h, api, n):
    mk_user(h)
    r = login(api)
    assert change(api, r, new="b" * n).status_code == 200


@pytest.mark.parametrize(
    "pw,expected",
    [("", EMPTY), ("a" * 7, TOO_SHORT), ("a" * 129, TOO_LONG)],
)
def test_register_password_policy_rejects(h, api, pw, expected):
    r = api.post("/api/v1/auth/register", json={"email": "n@x.test", "password": pw, "full_name": "N"})
    assert r.status_code == 422 and r.json() == expected
    assert fetch(h, User) == []


@pytest.mark.parametrize("n", [8, 128])
def test_register_password_policy_boundaries_accepted(h, api, n):
    r = api.post("/api/v1/auth/register", json={"email": "n@x.test", "password": "c" * n, "full_name": "N"})
    assert r.status_code == 201


def test_same_password_rejected(h, api):
    mk_user(h)
    r = login(api)
    c = change(api, r, new=TEMP)
    assert c.status_code == 422
    assert c.json() == {"detail": "New password must be different from your current password"}
    assert fetch(h, User)[0].must_change_password is True


def test_google_only_account_gets_clear_400(h, api):
    from app.core.security import create_access_token
    u = mk_user(h, password=None, must_change=False)
    tok = create_access_token(subject=str(u.id))
    c = api.post(URL, json={"current_password": "x", "new_password": NEW},
                 headers={"Authorization": f"Bearer {tok}"})
    assert c.status_code == 400
    detail = c.json()["detail"].lower()
    assert "no password" in detail and "google" in detail
    assert fetch(h, User)[0].password_hash is None


def test_deactivated_user_gets_401(h, api):
    mk_user(h)
    r = login(api)

    async def off():
        async with h.session() as s:
            u = (await s.execute(select(User))).scalars().first()
            u.is_active = False
            await s.commit()

    h.run(off())
    c = change(api, r)
    assert c.status_code == 401 and c.json() == {"detail": "Not authenticated"}
    assert verify_password(TEMP, fetch(h, User)[0].password_hash)


def test_requires_auth(api):
    assert api.post(URL, json={"current_password": "a", "new_password": "b"}).status_code == 401


def test_other_sessions_revoked_current_continues(h, api):
    mk_user(h)
    other = login(api)
    other_cookie = other.cookies.get("refresh_token")
    api.cookies.clear()
    mine = login(api)
    c = change(api, mine)
    assert c.status_code == 200
    rows = {t.token_hash: t for t in fetch(h, RefreshToken)}
    assert rows[hash_token(other_cookie)].revoked_at is not None
    assert rows[hash_token(other_cookie)].revoked_reason == "password_change"
    new_cookie = c.cookies.get("refresh_token")
    assert rows[hash_token(new_cookie)].revoked_at is None
    assert new_cookie != other_cookie
    # the other session's cookie is dead (refresh checks revoked_at before anything else)
    api.cookies.clear()
    api.cookies.set("refresh_token", other_cookie, path="/api/v1/auth")
    assert api.post("/api/v1/auth/refresh").status_code == 401


def test_two_requests_with_same_credentials_only_one_wins(h, api):
    # Sequential stand-in for the race: whichever request runs second sees the already-changed
    # hash (it re-reads the row under the lock) and must fail instead of overwriting.
    mk_user(h)
    r = login(api)
    first = change(api, r, new="first-new-pass")
    second = change(api, r, new="second-new-pass")
    assert first.status_code == 200
    assert second.status_code == 400 and second.json() == {"detail": "Current password is incorrect"}
    assert verify_password("first-new-pass", fetch(h, User)[0].password_hash)


def test_concurrent_service_calls_leave_exactly_one_winner(h):
    u = mk_user(h)

    async def attempt(new):
        async with h.session() as s:
            try:
                await svc.change_password(s, u.id, TEMP, new, user_agent=None, ip_address=None)
                return "ok"
            except svc.PasswordChangeError as e:
                return e.status_code
            except Exception as e:  # SQLite write-lock contention counts as "did not win"
                return type(e).__name__

    async def both():
        return await asyncio.gather(attempt("pass-one-11"), attempt("pass-two-22"))

    results = h.run(both())
    assert results.count("ok") == 1, results
    stored = fetch(h, User)[0].password_hash
    assert verify_password("pass-one-11", stored) != verify_password("pass-two-22", stored)
    assert len([t for t in fetch(h, RefreshToken) if t.revoked_at is None]) == 1


def test_user_row_is_locked_for_update_on_postgres():
    sql = str(svc.locked_user_query(uuid.uuid4()).compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql


def test_migration_is_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    assert len(heads) == 1  # one linear history; each new migration chains after the last
