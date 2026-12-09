"""POST /api/v1/auth/password/set (issue #67) and `has_password` on every user object.
No network: a fake verifier is injected; the real verifier's iat handling is tested in
test_google_signin.py against a locally generated key."""
import asyncio
import time
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.api.deps import PASSWORD_CHANGE_ALLOWED
from app.core.config import settings
from app.core.security import create_access_token, get_password_hash, hash_token, verify_password
from app.db.session import Base, get_db
from app.main import app
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services import password_set as svc
from app.services.google_identity import GoogleIdentity, GoogleTokenError, get_google_verifier
from app.services.password_change import PasswordChangeError

URL = "/api/v1/auth/password/set"
OLD = "old-password-1"
NEW = "brand-new-pass-9"
EMAIL = "a@x.test"
FAILED = {"detail": "Google sign-in failed"}
ALREADY = {"detail": "This account already has a password. Use change password instead."}


@compiles(CITEXT, "sqlite")
def _citext_sqlite(type_, compiler, **kw):
    return "TEXT COLLATE NOCASE"


@compiles(INET, "sqlite")
def _inet_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def h(harness):
    async def setup():
        async with harness.engine.begin() as conn:
            await conn.run_sync(
                lambda c: Base.metadata.create_all(c, tables=[User.__table__, RefreshToken.__table__])
            )

    harness.run(setup())
    return harness


class FakeVerifier:
    def __init__(self):
        self.tokens: dict[str, GoogleIdentity] = {}

    def add(self, token="good", email=EMAIL, age=0, issued_at=None):
        iat = issued_at if issued_at is not None else int(time.time()) - age
        self.tokens[token] = GoogleIdentity(email=email, name="G", picture=None, issued_at=iat)

    async def __call__(self, id_token):
        if id_token not in self.tokens:
            raise GoogleTokenError("bad token")
        return self.tokens[id_token]


@pytest.fixture
def google():
    return FakeVerifier()


@pytest.fixture
def api(h, google):
    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_google_verifier] = lambda: google
    yield TestClient(app)
    app.dependency_overrides.clear()


def mk_user(h, email=EMAIL, *, password=None, **kw):
    async def go():
        async with h.session() as s:
            u = User(
                email=email, full_name="A",
                password_hash=get_password_hash(password) if password else None, **kw,
            )
            s.add(u)
            await s.commit()
            return u

    return h.run(go())


def fetch(h, model):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(model))).scalars().all()

    return h.run(go())


def tok(user):
    return {"Authorization": f"Bearer {create_access_token(subject=str(user.id))}"}


def set_pw(api, user, credential="good", new=NEW):
    return api.post(URL, json={"google_credential": credential, "new_password": new}, headers=tok(user))


def login(api, email=EMAIL, password=NEW):
    return api.post("/api/v1/auth/login", json={"email": email, "password": password})


# ---------- success ----------

def test_google_only_user_sets_password_and_can_log_in(h, api, google):
    u = mk_user(h)
    google.add()
    r = set_pw(api, u)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"user", "access_token", "token_type"} and body["token_type"] == "bearer"
    assert body["user"]["has_password"] is True and body["user"]["must_change_password"] is False
    assert "password_hash" not in body["user"]
    assert "refresh_token" in r.cookies
    [row] = fetch(h, User)
    assert verify_password(NEW, row.password_hash)
    assert row.email_verified_at is not None
    assert login(api).status_code == 200
    assert login(api, password="wrong-password").status_code == 401


def test_new_access_token_works(h, api, google):
    u = mk_user(h)
    google.add()
    r = set_pw(api, u)
    me = api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {r.json()['access_token']}"})
    assert me.status_code == 200 and me.json()["has_password"] is True


def test_email_match_is_case_insensitive(h, api, google):
    u = mk_user(h, "Mixed.Case@x.test")
    google.add(email="mixed.CASE@X.test")
    assert set_pw(api, u).status_code == 200


def test_account_whose_password_was_cleared_by_google_linking(h, api, google):
    """Real flow: registered (unverified) -> Google sign-in clears the password -> sets one."""
    mk_user(h, password=OLD)
    google.add()
    linked = api.post("/api/v1/auth/google", json={"id_token": "good"})
    assert linked.status_code == 200 and linked.json()["user"]["has_password"] is False
    [row] = fetch(h, User)
    assert row.password_hash is None
    r = set_pw(api, row)
    assert r.status_code == 200 and r.json()["user"]["has_password"] is True
    assert login(api).status_code == 200
    assert login(api, password=OLD).status_code == 401


def test_user_created_by_google_sign_in_sets_password(h, api, google):
    google.add(email="new@x.test")
    signed = api.post("/api/v1/auth/google", json={"id_token": "good"})
    assert signed.json()["user"]["has_password"] is False
    r = api.post(
        URL, json={"google_credential": "good", "new_password": NEW},
        headers={"Authorization": f"Bearer {signed.json()['access_token']}"},
    )
    assert r.status_code == 200
    assert login(api, "new@x.test").status_code == 200


def test_boundary_ages_accepted(h, api, google):
    u = mk_user(h)
    google.add(age=svc.MAX_CREDENTIAL_AGE_SECONDS - 5)
    assert set_pw(api, u).status_code == 200


# ---------- sessions ----------

def test_all_sessions_revoked_and_new_cookie_works(h, api, google):
    u = mk_user(h)
    old = []
    for _ in range(2):
        old.append(RefreshToken(
            user_id=u.id, token_hash=hash_token(uuid.uuid4().hex), family_id=uuid.uuid4(),
            expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        ))

    async def seed():
        async with h.session() as s:
            s.add_all(old)
            await s.commit()

    h.run(seed())
    google.add()
    r = set_pw(api, u)
    assert r.status_code == 200
    rows = {t.token_hash: t for t in fetch(h, RefreshToken)}
    for t in old:
        assert rows[t.token_hash].revoked_at is not None
        assert rows[t.token_hash].revoked_reason == "password_change"
    fresh = rows[hash_token(r.cookies["refresh_token"])]
    assert fresh.revoked_at is None
    assert len([t for t in rows.values() if t.revoked_at is None]) == 1
    sessions = api.get(
        "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {r.json()['access_token']}"}
    )
    assert [s["is_current"] for s in sessions.json()["items"]] == [True]


# ---------- later Google sign-in must not wipe the password ----------

def test_later_google_sign_in_keeps_the_password(h, api, google):
    # email_verified_at NULL + a password is exactly what #53 option B clears on linking.
    u = mk_user(h)
    assert u.email_verified_at is None
    google.add()
    assert set_pw(api, u).status_code == 200
    r = api.post("/api/v1/auth/google", json={"id_token": "good"})
    assert r.status_code == 200 and r.json()["user"]["has_password"] is True
    [row] = fetch(h, User)
    assert verify_password(NEW, row.password_hash)
    assert login(api).status_code == 200
    assert not [t for t in fetch(h, RefreshToken) if t.revoked_reason == "google_link"]


def test_existing_email_verified_at_is_kept(h, api, google):
    stamp = datetime(2025, 1, 2, tzinfo=timezone.utc)
    u = mk_user(h, email_verified_at=stamp)
    google.add()
    assert set_pw(api, u).status_code == 200
    assert fetch(h, User)[0].email_verified_at.replace(tzinfo=timezone.utc) == stamp


# ---------- credential rejection: always 401 "Google sign-in failed", nothing changes ----------

def assert_untouched(h):
    [row] = fetch(h, User)
    assert row.password_hash is None and row.email_verified_at is None
    assert fetch(h, RefreshToken) == []


def test_unknown_token(h, api, google):
    u = mk_user(h)
    r = set_pw(api, u, "garbage")
    assert r.status_code == 401 and r.json() == FAILED
    assert "refresh_token" not in r.cookies
    assert_untouched(h)


def test_stale_token(h, api, google):
    u = mk_user(h)
    google.add(age=svc.MAX_CREDENTIAL_AGE_SECONDS + 60)
    r = set_pw(api, u)
    assert r.status_code == 401 and r.json() == FAILED
    assert_untouched(h)


def test_future_dated_iat(h, api, google):
    u = mk_user(h)
    google.add(issued_at=int(time.time()) + 3600)
    r = set_pw(api, u)
    assert r.status_code == 401 and r.json() == FAILED
    assert_untouched(h)


def test_small_clock_skew_in_the_future_is_tolerated(h, api, google):
    u = mk_user(h)
    google.add(issued_at=int(time.time()) + 3)
    assert set_pw(api, u).status_code == 200


def test_missing_iat_is_stale(h, api, google):
    u = mk_user(h)
    google.tokens["good"] = GoogleIdentity(email=EMAIL, name=None, picture=None)
    r = set_pw(api, u)
    assert r.status_code == 401 and r.json() == FAILED
    assert_untouched(h)


def test_token_for_another_account(h, api, google):
    u = mk_user(h)
    mk_user(h, "other@x.test")
    google.add(email="other@x.test")
    r = set_pw(api, u)
    assert r.status_code == 401 and r.json() == FAILED
    assert_untouched_for(h, EMAIL)


def assert_untouched_for(h, email):
    row = next(u for u in fetch(h, User) if u.email == email)
    assert row.password_hash is None and row.email_verified_at is None
    assert fetch(h, RefreshToken) == []


def test_unverified_email_token_is_rejected_by_the_verifier(h, api, google):
    # The verifier raises GoogleTokenError for email_verified != true (tested against the real
    # verifier in test_google_signin.py); here that surfaces as the same 401.
    u = mk_user(h)
    r = set_pw(api, u, "unverified")
    assert r.status_code == 401 and r.json() == FAILED
    assert_untouched(h)


def test_no_oracle_bad_credential_on_account_with_password_is_401_not_400(h, api):
    u = mk_user(h, password=OLD)
    r = set_pw(api, u, "garbage")
    assert r.status_code == 401 and r.json() == FAILED


# ---------- other refusals ----------

def test_account_already_has_password(h, api, google):
    u = mk_user(h, password=OLD)
    google.add()
    r = set_pw(api, u)
    assert r.status_code == 400 and r.json() == ALREADY
    assert verify_password(OLD, fetch(h, User)[0].password_hash)
    assert fetch(h, RefreshToken) == []


@pytest.mark.parametrize(
    "pw,expected",
    [
        ("", {"detail": "Password must not be empty"}),
        ("a" * 7, {"detail": "Password must be at least 8 characters"}),
        ("a" * 129, {"detail": "Password must be at most 128 characters"}),
    ],
)
def test_password_policy(h, api, google, pw, expected):
    u = mk_user(h)
    google.add()
    r = set_pw(api, u, new=pw)
    assert r.status_code == 422 and r.json() == expected
    assert_untouched(h)


@pytest.mark.parametrize("n", [8, 128])
def test_password_policy_boundaries(h, api, google, n):
    u = mk_user(h)
    google.add()
    assert set_pw(api, u, new="p" * n).status_code == 200


def test_policy_failure_does_not_consume_anything_so_retry_works(h, api, google):
    u = mk_user(h)
    google.add()
    assert set_pw(api, u, new="short").status_code == 422
    assert set_pw(api, u).status_code == 200


@pytest.mark.parametrize("body", [{}, {"new_password": NEW}, {"google_credential": "x"},
                                  {"google_credential": "", "new_password": NEW},
                                  {"google_credential": "x" * 10_000, "new_password": NEW}])
def test_bad_body_is_422(h, api, google, body):
    u = mk_user(h)
    assert api.post(URL, json=body, headers=tok(u)).status_code == 422


def test_unauthenticated_is_401(h, api, google):
    google.add()
    r = api.post(URL, json={"google_credential": "good", "new_password": NEW})
    assert r.status_code == 401 and r.json() == {"detail": "Not authenticated"}
    r = api.post(URL, json={"google_credential": "good", "new_password": NEW},
                 headers={"Authorization": "Bearer nonsense"})
    assert r.status_code == 401


def test_deactivated_user_is_401(h, api, google):
    u = mk_user(h, is_active=False)
    google.add()
    r = set_pw(api, u)
    assert r.status_code == 401 and r.json() == {"detail": "Not authenticated"}
    assert fetch(h, User)[0].password_hash is None


def test_unconfigured_is_503(h, api, monkeypatch):
    app.dependency_overrides.pop(get_google_verifier)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    u = mk_user(h)
    r = set_pw(api, u)
    assert r.status_code == 503 and r.json() == {"detail": "Google sign-in is not configured"}


def test_unconfigured_still_401_without_auth(h, api, monkeypatch):
    app.dependency_overrides.pop(get_google_verifier)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    r = api.post(URL, json={"google_credential": "x", "new_password": NEW})
    assert r.status_code == 401


def test_google_unreachable_is_503(h, api):
    from app.services.google_identity import GoogleUnavailableError

    async def down(_):
        raise GoogleUnavailableError("no certs")

    app.dependency_overrides[get_google_verifier] = lambda: down
    u = mk_user(h)
    r = set_pw(api, u)
    assert r.status_code == 503
    assert r.json() == {"detail": "Google sign-in is temporarily unavailable"}


# ---------- must_change_password ----------

def test_set_is_not_in_the_must_change_allow_list():
    assert ("POST", URL) not in PASSWORD_CHANGE_ALLOWED


def test_must_change_user_gets_403(h, api, google):
    u = mk_user(h, password=OLD, must_change_password=True)
    google.add()
    r = set_pw(api, u)
    assert r.status_code == 403 and r.json() == {"detail": "password_change_required"}
    assert verify_password(OLD, fetch(h, User)[0].password_hash)


# ---------- concurrency ----------

def test_second_call_after_success_gets_already_has_password(h, api, google):
    u = mk_user(h)
    google.add()
    assert set_pw(api, u, new="first-new-pass").status_code == 200
    second = set_pw(api, u, new="second-new-pass")
    assert second.status_code == 400 and second.json() == ALREADY
    assert verify_password("first-new-pass", fetch(h, User)[0].password_hash)


def test_concurrent_service_calls_leave_exactly_one_winner(h):
    u = mk_user(h)
    ident = GoogleIdentity(email=EMAIL, name=None, picture=None, issued_at=int(time.time()))

    async def attempt(new):
        async with h.session() as s:
            try:
                await svc.set_password(s, u.id, ident, new, user_agent=None, ip_address=None)
                return "ok"
            except PasswordChangeError as e:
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
    from app.services.password_change import locked_user_query

    sql = str(locked_user_query(uuid.uuid4()).compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql


def test_set_uses_a_compare_and_swap_on_a_null_hash(h):
    """If the lock were ever lost, the UPDATE still only matches a NULL hash."""
    u = mk_user(h, password=OLD)
    ident = GoogleIdentity(email=EMAIL, name=None, picture=None, issued_at=int(time.time()))

    async def go():
        async with h.session() as s:
            return await svc._swap_in_password(s, u.id, "hash-x")

    assert h.run(go()) is False


# ---------- has_password on every endpoint that returns a user ----------

def test_has_password_on_register_login_google_me_change(h, api, google):
    reg = api.post("/api/v1/auth/register", json={"email": "r@x.test", "password": "register-pass", "full_name": "R"})
    assert reg.status_code == 201 and reg.json()["user"]["has_password"] is True
    log = api.post("/api/v1/auth/login", json={"email": "r@x.test", "password": "register-pass"})
    assert log.json()["user"]["has_password"] is True
    hdr = {"Authorization": f"Bearer {log.json()['access_token']}"}
    assert api.get("/api/v1/auth/me", headers=hdr).json()["has_password"] is True
    ch = api.post("/api/v1/auth/password/change", headers=hdr,
                  json={"current_password": "register-pass", "new_password": "another-pass-2"})
    assert ch.status_code == 200 and ch.json()["user"]["has_password"] is True

    google.add(email="g@x.test")
    g = api.post("/api/v1/auth/google", json={"id_token": "good"})
    assert g.json()["user"]["has_password"] is False
    me = api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {g.json()['access_token']}"})
    assert me.json()["has_password"] is False
    assert "password_hash" not in me.json()
