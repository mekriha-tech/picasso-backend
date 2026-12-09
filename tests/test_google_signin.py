"""POST /api/v1/auth/google (issues #35, #43). No network anywhere: the endpoint tests inject a
fake verifier; the real verifier's claim checks run against a locally generated key whose
certificate is served by a stub transport in place of Google's cert endpoint."""
import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from google.auth import crypt, exceptions as google_exceptions, jwt as google_jwt
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.config import settings
from app.core.security import get_password_hash, hash_token
from app.db.session import Base, get_db
from app.main import app
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services import google_identity, google_signin
from app.services.google_identity import (
    GoogleIdentity,
    GoogleTokenError,
    GoogleUnavailableError,
    get_google_verifier,
)

URL = "/api/v1/auth/google"
CLIENT_ID = "test-client.apps.googleusercontent.com"
TEMP = "temp-pass-1"
PIC = "https://lh3.googleusercontent.com/a/pic"
FAILED = {"detail": "Google sign-in failed"}
GENERIC_LOGIN = {"detail": "Invalid email or password"}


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
    """Maps a token string to an identity; anything else is invalid."""

    def __init__(self):
        self.tokens: dict[str, GoogleIdentity] = {}

    def add(self, token="good", email="a@x.test", name="Google Name", picture=PIC):
        self.tokens[token] = GoogleIdentity(email=email, name=name, picture=picture)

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


def mk_user(h, email="a@x.test", **kw):
    password = kw.pop("password", TEMP)

    async def go():
        async with h.session() as s:
            u = User(
                email=email, full_name=kw.pop("full_name", "Existing"),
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


def sign_in(api, token="good"):
    return api.post(URL, json={"id_token": token})


def bearer(r):
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def password_login(api, email="a@x.test", password=TEMP):
    return api.post("/api/v1/auth/login", json={"email": email, "password": password})


def assert_nothing_issued(h, r):
    assert "refresh_token" not in r.cookies
    assert fetch(h, RefreshToken) == []


# ---------- new account ----------

def test_new_user_created_and_signed_in(h, api, google):
    google.add(email="new@x.test")
    r = sign_in(api)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"user", "access_token", "token_type"} and body["token_type"] == "bearer"
    assert set(body["user"]) == {"id", "email", "full_name", "is_admin", "must_change_password", "has_password"}
    assert body["user"]["email"] == "new@x.test" and body["user"]["full_name"] == "Google Name"
    assert body["user"]["is_admin"] is False and body["user"]["must_change_password"] is False
    assert body["user"]["has_password"] is False
    cookie_header = r.headers["set-cookie"].lower()
    assert "httponly" in cookie_header and "samesite=lax" in cookie_header
    assert "path=/api/v1/auth" in cookie_header
    [user] = fetch(h, User)
    assert user.password_hash is None and user.email_verified_at is not None
    assert user.avatar_url == PIC and user.last_login_at is not None
    assert user.is_admin is False and user.is_active is True
    [session] = fetch(h, RefreshToken)
    assert session.token_hash == hash_token(r.cookies["refresh_token"])
    assert api.get("/api/v1/auth/me", headers=bearer(r)).status_code == 200


def test_new_user_without_name_or_picture(h, api, google):
    google.add(email="nameless@x.test", name=None, picture=None)
    r = sign_in(api)
    assert r.status_code == 200 and r.json()["user"]["full_name"] == "nameless"
    assert fetch(h, User)[0].avatar_url is None


def test_second_sign_in_reuses_the_account(h, api, google):
    google.add()
    first, second = sign_in(api), sign_in(api)
    assert first.json()["user"]["id"] == second.json()["user"]["id"]
    assert len(fetch(h, User)) == 1
    assert all(t.revoked_at is None for t in fetch(h, RefreshToken))


def test_password_login_for_google_only_account_is_generic(h, api, google):
    google.add()
    sign_in(api)
    r = password_login(api, password="anything-at-all")
    assert r.status_code == 401 and r.json() == GENERIC_LOGIN


# ---------- linking ----------

def test_links_existing_password_account_case_insensitively(h, api, google):
    existing = mk_user(
        h, "Mixed.Case@x.test", avatar_url="https://cdn.test/mine.jpg",
        email_verified_at=datetime(2025, 1, 2, tzinfo=timezone.utc),
    )
    assert password_login(api, "mixed.case@x.test").status_code == 200
    google.add(email="mixed.CASE@X.test")
    r = sign_in(api)
    assert r.status_code == 200 and r.json()["user"]["id"] == str(existing.id)
    [user] = fetch(h, User)
    assert user.full_name == "Existing" and user.avatar_url == "https://cdn.test/mine.jpg"
    assert user.email == "Mixed.Case@x.test" and user.email_verified_at is not None
    # on a verified account the password keeps working, and existing sessions survive
    assert password_login(api, "Mixed.Case@x.test").status_code == 200
    assert all(t.revoked_at is None for t in fetch(h, RefreshToken))


def test_link_fills_only_an_empty_avatar_and_keeps_verified_at(h, api, google):
    verified = datetime(2025, 1, 2, tzinfo=timezone.utc)
    mk_user(h, email_verified_at=verified)
    google.add()
    assert sign_in(api).status_code == 200
    [user] = fetch(h, User)
    assert user.avatar_url == PIC
    assert user.email_verified_at.replace(tzinfo=timezone.utc) == verified


def test_admin_created_artist_temporary_password_is_invalidated(h, api, google):
    mk_user(h, must_change_password=True, artist_status="approved")
    temp_session = password_login(api)  # someone used the handed-over password
    old_cookie = temp_session.cookies["refresh_token"]
    api.cookies.clear()
    google.add()
    r = sign_in(api)
    assert r.status_code == 200 and r.json()["user"]["must_change_password"] is False
    [user] = fetch(h, User)
    assert user.password_hash is None and user.must_change_password is False
    old = password_login(api)
    assert old.status_code == 401 and old.json() == GENERIC_LOGIN
    rows = {t.token_hash: t for t in fetch(h, RefreshToken)}
    assert rows[hash_token(old_cookie)].revoked_reason == "google_link"
    assert rows[hash_token(old_cookie)].revoked_at is not None
    assert rows[hash_token(r.cookies["refresh_token"])].revoked_at is None
    # the new session is not restricted by the forced-change gate
    assert api.get("/api/v1/auth/sessions", headers=bearer(r)).status_code == 200


# ---------- leftover credentials on unverified accounts (#53, option B) ----------

def old_session(api, email="a@x.test"):
    """Password-login before the Google sign-in; returns that session's refresh cookie."""
    r = password_login(api, email)
    assert r.status_code == 200, r.text
    cookie = r.cookies["refresh_token"]
    api.cookies.clear()
    return cookie


def live_sessions(api, r):
    """The caller's unrevoked sessions, as seen with the access token of sign-in `r`. (A live
    /auth/refresh is not exercised: SQLite returns naive expiry timestamps.)"""
    res = api.get("/api/v1/auth/sessions", headers=bearer(r))
    assert res.status_code == 200, res.text
    return res.json()["items"]


def test_linking_unverified_password_account_removes_password_and_sessions(h, api, google):
    existing = mk_user(h)  # anyone could have registered this address
    first, second = old_session(api), old_session(api)
    google.add()
    r = sign_in(api)
    assert r.status_code == 200 and r.json()["user"]["id"] == str(existing.id)
    assert r.json()["user"]["must_change_password"] is False
    new = r.cookies["refresh_token"]
    [user] = fetch(h, User)
    assert user.password_hash is None and user.must_change_password is False
    assert user.email_verified_at is not None
    rows = {t.token_hash: t for t in fetch(h, RefreshToken)}
    for cookie in (first, second):
        assert rows[hash_token(cookie)].revoked_at is not None
        assert rows[hash_token(cookie)].revoked_reason == "google_link"
    assert rows[hash_token(new)].revoked_at is None
    old = password_login(api)
    assert old.status_code == 401 and old.json() == GENERIC_LOGIN
    [current] = live_sessions(api, r)
    assert current["is_current"] is True
    api.cookies.clear()
    replay = api.post("/api/v1/auth/refresh", headers={"Cookie": f"refresh_token={first}"})
    assert replay.status_code == 401
    assert {t.token_hash: t for t in fetch(h, RefreshToken)}[hash_token(new)].revoked_at is None


def test_later_google_sign_in_does_not_revoke_again(h, api, google):
    mk_user(h)
    google.add()
    first = sign_in(api)
    verified_at = fetch(h, User)[0].email_verified_at
    assert sign_in(api).status_code == 200
    assert fetch(h, User)[0].email_verified_at == verified_at
    assert len(fetch(h, RefreshToken)) == 2
    assert all(t.revoked_at is None for t in fetch(h, RefreshToken))
    assert first.status_code == 200


def test_linking_verified_password_account_keeps_password_and_sessions(h, api, google):
    mk_user(h, email_verified_at=datetime(2025, 1, 2, tzinfo=timezone.utc))
    cookie = old_session(api)
    google.add()
    r = sign_in(api)
    assert r.status_code == 200 and len(live_sessions(api, r)) == 2
    rows = {t.token_hash: t for t in fetch(h, RefreshToken)}
    assert rows[hash_token(cookie)].revoked_at is None
    assert password_login(api).status_code == 200


def test_linking_unverified_admin_keeps_password_and_sessions(h, api, google):
    mk_user(h, is_admin=True)  # the HTML admin panel needs the password
    cookie = old_session(api)
    google.add()
    r = sign_in(api)
    assert r.status_code == 200 and len(live_sessions(api, r)) == 2
    [user] = fetch(h, User)
    assert user.password_hash and user.is_admin is True and user.email_verified_at is not None
    rows = {t.token_hash: t for t in fetch(h, RefreshToken)}
    assert rows[hash_token(cookie)].revoked_at is None
    assert password_login(api).status_code == 200


def test_linking_google_only_account_revokes_nothing(h, api, google):
    mk_user(h, password=None)
    google.add()
    first, second = sign_in(api), sign_in(api)
    assert first.status_code == 200 and second.status_code == 200
    assert fetch(h, User)[0].password_hash is None
    assert all(t.revoked_at is None for t in fetch(h, RefreshToken))


# ---------- refusals ----------

def test_deactivated_user_gets_login_error_and_is_untouched(h, api, google):
    mk_user(h, is_active=False, must_change_password=True)
    google.add()
    r = sign_in(api)
    assert r.status_code == 401 and r.json() == GENERIC_LOGIN
    assert_nothing_issued(h, r)
    [user] = fetch(h, User)
    assert user.password_hash and user.must_change_password is True
    assert user.avatar_url is None and user.email_verified_at is None


def test_existing_admin_can_sign_in_and_stays_admin(h, api, google):
    mk_user(h, is_admin=True)
    google.add()
    r = sign_in(api)
    assert r.status_code == 200 and r.json()["user"]["is_admin"] is True


def test_admin_is_never_auto_promoted(h, api, google):
    mk_user(h, "boss@x.test", is_admin=True)
    google.add("other", email="boss@other.test")
    r = sign_in(api, "other")
    assert r.status_code == 200 and r.json()["user"]["is_admin"] is False
    mk_user(h, "buyer@x.test")
    google.add("buyer", email="buyer@x.test")
    assert sign_in(api, "buyer").json()["user"]["is_admin"] is False


def test_rejected_token_is_401_and_creates_nothing(h, api):
    r = sign_in(api, "garbage")
    assert r.status_code == 401 and r.json() == FAILED
    assert fetch(h, User) == []
    assert_nothing_issued(h, r)


def test_google_unreachable_is_503(h, api):
    async def down(_):
        raise GoogleUnavailableError("no certs")

    app.dependency_overrides[get_google_verifier] = lambda: down
    r = sign_in(api)
    assert r.status_code == 503
    assert r.json() == {"detail": "Google sign-in is temporarily unavailable"}


@pytest.mark.parametrize("body", [{}, {"id_token": ""}, {"id_token": "x" * 10_000}])
def test_bad_body_is_422(h, api, body):
    assert api.post(URL, json=body).status_code == 422


def test_unconfigured_is_503_and_other_auth_still_works(h, api, monkeypatch):
    app.dependency_overrides.pop(get_google_verifier)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    r = sign_in(api)
    assert r.status_code == 503 and r.json() == {"detail": "Google sign-in is not configured"}
    mk_user(h)
    assert password_login(api).status_code == 200


# ---------- concurrency ----------

def test_lost_race_on_first_sign_in_links_instead_of_failing(h, api, google, monkeypatch):
    """The other request inserts between our SELECT and INSERT: simulated by hiding the existing
    row from the first lookup, so the insert hits the real unique index."""
    winner = mk_user(h, password=None)
    real = google_signin._find_locked
    calls = []

    async def stale_first(db, email):
        calls.append(email)
        return None if len(calls) == 1 else await real(db, email)

    monkeypatch.setattr(google_signin, "_find_locked", stale_first)
    google.add(email="A@x.test")
    r = sign_in(api)
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == str(winner.id)
    assert len(calls) == 2 and len(fetch(h, User)) == 1 and len(fetch(h, RefreshToken)) == 1


def test_user_lookup_locks_the_row_on_postgres():
    sql = str(google_signin.locked_user_by_email("a@x.test").compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql


# ---------- the real verifier's claim checks ----------

def _keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return private, cert.public_bytes(serialization.Encoding.PEM).decode()


@pytest.fixture(scope="module")
def keys():
    return _keypair(), _keypair()


@pytest.fixture
def real(keys, monkeypatch):
    """The production verifier, with Google's cert endpoint replaced by our certificate."""
    (private, cert), _ = keys
    seen = {"urls": [], "threads": [], "timeouts": []}

    class Resp:
        status = 200
        data = json.dumps({"kid-1": cert}).encode()

    def transport(url, method="GET", timeout=None, **kw):
        seen["urls"].append(url)
        seen["timeouts"].append(timeout)
        seen["threads"].append(threading.get_ident())
        return Resp()

    monkeypatch.setattr(google_identity, "_new_transport", lambda: transport)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", CLIENT_ID)
    verifier = get_google_verifier()

    def verify(token):
        return asyncio.run(verifier(token))

    verify.seen = seen
    return verify


def make_token(private, **overrides):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1234",
        "email": "g@x.test", "email_verified": True, "name": "G Person", "picture": PIC,
        "iat": now, "exp": now + 3600,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    signer = crypt.RSASigner.from_string(private, key_id="kid-1")
    return google_jwt.encode(signer, claims).decode()


@pytest.mark.parametrize("issuer", ["accounts.google.com", "https://accounts.google.com"])
def test_real_verifier_accepts_a_good_token_off_the_event_loop(real, keys, issuer):
    iat = int(time.time())
    identity = real(make_token(keys[0][0], iss=issuer, iat=iat, exp=iat + 3600))
    assert identity == GoogleIdentity(email="g@x.test", name="G Person", picture=PIC, issued_at=iat)
    assert real.seen["urls"] == ["https://www.googleapis.com/oauth2/v1/certs"]
    assert real.seen["threads"][0] != threading.get_ident()
    assert real.seen["timeouts"][0] <= 10


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "someone-else.apps.googleusercontent.com"},
        {"iss": "https://evil.example"},
        {"iat": 1_000_000, "exp": 1_000_600},
        {"email_verified": False},
        {"email_verified": None},
        {"email_verified": "false"},
        {"email": None},
        {"email": ""},
        {"exp": None},
        {"iat": None},
        {"iat": int(time.time()) + 3600, "exp": int(time.time()) + 7200},
        {"iat": "yesterday"},
    ],
    ids=[
        "wrong-audience", "wrong-issuer", "expired", "unverified", "no-verified-claim",
        "string-false", "no-email", "empty-email", "no-expiry", "no-iat", "future-iat", "string-iat",
    ],
)
def test_real_verifier_rejects_bad_claims(real, keys, overrides):
    with pytest.raises(GoogleTokenError):
        real(make_token(keys[0][0], **overrides))


def test_real_verifier_reports_iat_and_tolerates_small_skew(real, keys):
    now = int(time.time())
    identity = real(make_token(keys[0][0], iat=now + 5, exp=now + 3600))
    assert identity.issued_at == now + 5


def test_real_verifier_rejects_tampered_and_foreign_tokens(real, keys):
    good = make_token(keys[0][0])
    header, _, signature = good.split(".")
    other_payload = make_token(keys[0][0], email="victim@x.test").split(".")[1]
    unsigned = "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0." + other_payload + "."
    for token in (
        f"{header}.{other_payload}.{signature}",  # payload swapped under an old signature
        make_token(keys[1][0]),                   # signed by a key Google does not publish
        unsigned,
        "not-a-jwt",
        "a.b.c",
    ):
        with pytest.raises(GoogleTokenError):
            real(token)


def test_real_verifier_ignores_a_non_https_picture(real, keys):
    assert real(make_token(keys[0][0], picture="javascript:alert(1)")).picture is None


def test_real_verifier_maps_network_failure_to_unavailable(real, keys, monkeypatch):
    def broken(url, **kw):
        raise google_exceptions.TransportError("boom")

    monkeypatch.setattr(google_identity, "_new_transport", lambda: broken)
    with pytest.raises(GoogleUnavailableError):
        real(make_token(keys[0][0]))


def test_no_verifier_without_client_id(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    assert get_google_verifier() is None
