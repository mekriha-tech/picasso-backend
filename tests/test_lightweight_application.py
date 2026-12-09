"""Lightweight artist application (issue #76): optional works (0-2), phone + contact email,
admin panel fields and waiting badge, approval visible in /auth/me without re-login.
HTTP-level tests; the SQLite harness stands in for Postgres."""
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.admin_panel.auth import get_session_admin_user
from app.api.deps import get_current_user  # noqa: F401
from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app
from app.models.application_work import ApplicationWork
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.user import ArtistStatus, User
from app.services import artist_applications as svc
from app.services.artist_applications import DEFAULT_PRIMARY_MEDIUM, MAX_APPLICATION_WORKS

BASE = "/api/v1/me/artist-application"


@compiles(CITEXT, "sqlite")
def _citext_sqlite(type_, compiler, **kw):
    return "TEXT COLLATE NOCASE"


@compiles(INET, "sqlite")
def _inet_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def h(harness):
    return harness


@pytest.fixture
def api(h):
    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    yield TestClient(app)
    app.dependency_overrides.clear()


def mk_user(h, email="collector@example.test", **kw):
    async def go():
        async with h.session() as s:
            u = User(email=email, full_name="Col", **kw)
            s.add(u)
            await s.commit()
            return u

    return h.run(go())


def auth(user):
    return {"Authorization": f"Bearer {create_access_token(subject=str(user.id))}"}


def rows(h, model, *where):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(model).where(*where))).scalars().all()

    return h.run(go())


def body(**over):
    b = {"full_name": "Meera Rao", "phone": "98765 43210"}
    b.update(over)
    return b


def work(i):
    return {"title": f"Work {i}", "image_url": f"https://img.test/{i}.jpg"}


def draft(api, user, **over):
    r = api.post(BASE, json=body(**over), headers=auth(user))
    assert r.status_code == 200, r.text
    return r.json()


def add_works(api, user, n):
    for i in range(n):
        r = api.put(f"{BASE}/works/{i}", json=work(i), headers=auth(user))
        assert r.status_code == 200, r.text


# ---------- draft fields ----------

def test_minimal_draft_needs_only_name_and_phone(h, api):
    u = mk_user(h)
    out = draft(api, u)
    assert out["phone"] == "+919876543210"
    assert out["location"] is None and out["primary_medium"] is None
    assert out["contact_email"] == "collector@example.test"
    assert out["works"] == []


@pytest.mark.parametrize("raw", [
    "9876543210", "+91 98765 43210", "919876543210", "09876543210", "+91-98765-43210", " 98765 43210 ",
])
def test_phone_is_normalised(h, api, raw):
    assert draft(api, mk_user(h), phone=raw)["phone"] == "+919876543210"


@pytest.mark.parametrize("raw", ["12345", "5876543210", "98765432101", "abcdefghij", "+1 4155550100"])
def test_invalid_phone_rejected_on_save(h, api, raw):
    r = api.post(BASE, json=body(phone=raw), headers=auth(mk_user(h)))
    assert r.status_code == 422
    assert "Enter a valid 10-digit mobile number" in r.text


def test_contact_email_validated_and_stored(h, api):
    u = mk_user(h)
    assert draft(api, u, contact_email=" Meera@Studio.test ")["contact_email"] == "Meera@Studio.test"
    r = api.post(BASE, json=body(contact_email="not-an-email"), headers=auth(u))
    assert r.status_code == 422 and "Enter a valid email address" in r.text


def test_blank_optional_fields_become_null(h, api):
    out = draft(api, mk_user(h), location="  ", primary_medium="", contact_email="")
    assert out["location"] is None and out["primary_medium"] is None
    assert out["contact_email"] == "collector@example.test"


# ---------- submit ----------

@pytest.mark.parametrize("n", [0, 1, 2])
def test_submit_with_zero_to_two_works(h, api, n):
    u = mk_user(h)
    draft(api, u)
    add_works(api, u, n)
    r = api.post(f"{BASE}/submit", json=None, headers=auth(u))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "submitted" and len(r.json()["works"]) == n
    assert rows(h, User, User.id == u.id)[0].artist_status == ArtistStatus.pending


def test_max_constant_and_third_slot_refused(h, api):
    assert MAX_APPLICATION_WORKS == 2
    u = mk_user(h)
    draft(api, u)
    r = api.put(f"{BASE}/works/2", json=work(2), headers=auth(u))
    assert r.status_code == 422 and r.json() == {"detail": "slot must be 0 or 1"}


def test_submit_with_three_legacy_works_rejected(h, api):
    u = mk_user(h)
    out = draft(api, u)

    async def go():
        async with h.session() as s:
            s.add_all([ApplicationWork(application_id=uuid.UUID(out["id"]), slot_index=i, title="t",
                                       image_url="https://i/x.jpg") for i in range(3)])
            await s.commit()

    h.run(go())
    r = api.post(f"{BASE}/submit", headers=auth(u))
    assert r.status_code == 422
    assert r.json() == {"detail": {"works": ["You can add up to 2 works."]}}
    # the legacy third slot can still be cleared
    assert api.delete(f"{BASE}/works/2", headers=auth(u)).status_code == 204
    assert api.post(f"{BASE}/submit", headers=auth(u)).status_code == 200


def test_submit_without_phone_rejected(h, api):
    u = mk_user(h)
    draft(api, u, phone=None)
    r = api.post(f"{BASE}/submit", headers=auth(u))
    assert r.status_code == 422
    assert r.json() == {"detail": {"phone": ["Tell us your phone number."]}}


def test_one_open_application_rule_unchanged(h, api):
    u = mk_user(h)
    draft(api, u)
    api.post(f"{BASE}/submit", headers=auth(u))
    r = api.post(f"{BASE}/submit", headers=auth(u))
    assert r.status_code == 409
    assert api.post(BASE, json=body(), headers=auth(u)).status_code == 409
    assert len(rows(h, ArtistApplication)) == 1


def test_reapply_cooldown_unchanged(h, api, monkeypatch):
    # SQLite hands back naive datetimes; Postgres returns aware ones. Make the harness match.
    real = svc.get_last_rejected_application

    async def aware(db, user_id):
        a = await real(db, user_id)
        if a is not None and a.reviewed_at is not None and a.reviewed_at.tzinfo is None:
            a.reviewed_at = a.reviewed_at.replace(tzinfo=timezone.utc)
        return a

    monkeypatch.setattr(svc, "get_last_rejected_application", aware)
    u = mk_user(h, artist_status=ArtistStatus.rejected)
    when = datetime.now(timezone.utc) - timedelta(days=5)

    async def go():
        async with h.session() as s:
            s.add(ArtistApplication(user_id=u.id, status=ApplicationStatus.rejected, full_name="x",
                                    reviewed_at=when, rejection_reason="no"))
            await s.commit()

    h.run(go())
    draft(api, u)
    r = api.post(f"{BASE}/submit", headers=auth(u))
    assert r.status_code == 422
    expected = (when + timedelta(days=30)).date().isoformat()
    assert r.json() == {"detail": {"non_field_errors": [f"You can reapply on {expected}."]}}


# ---------- approval ----------

def mk_admin(h):
    return mk_user(h, "boss@example.test", is_admin=True)


def submitted(h, api, n, email="collector@example.test", **over):
    u = mk_user(h, email)
    draft(api, u, **over)
    add_works(api, u, n)
    assert api.post(f"{BASE}/submit", headers=auth(u)).status_code == 200
    return u


def approve(h, user):
    app_row = rows(h, ArtistApplication, ArtistApplication.user_id == user.id)[0]
    admin = rows(h, User, User.is_admin.is_(True))[0]

    async def go():
        async with h.session() as s:
            a = await svc.get_application_by_id(s, app_row.id)
            return await svc.approve_application(s, a, admin)

    return h.run(go())


def test_approve_without_works_creates_profile_only_with_default_medium(h, api):
    mk_admin(h)
    u = submitted(h, api, 0)
    profile = approve(h, u)
    assert profile.display_name == "Meera Rao"
    assert profile.primary_medium == DEFAULT_PRIMARY_MEDIUM
    assert rows(h, Artwork) == []


def test_approve_with_given_medium_and_one_work(h, api):
    mk_admin(h)
    u = submitted(h, api, 1, primary_medium="Watercolour")
    profile = approve(h, u)
    assert profile.primary_medium == "Watercolour"
    [art] = rows(h, Artwork)
    assert art.title == "Work 0" and art.status.value == "draft" and art.artist_id == profile.id


def test_approve_with_two_works_creates_two_drafts(h, api):
    mk_admin(h)
    approve(h, submitted(h, api, 2))
    assert len(rows(h, Artwork)) == 2


def test_old_application_without_phone_is_approvable(h):
    admin = mk_admin(h)
    u = mk_user(h)

    async def go():
        async with h.session() as s:
            a = ArtistApplication(user_id=u.id, status=ApplicationStatus.submitted, full_name="Old Timer",
                                  location="Pune", primary_medium="Oil")
            s.add(a)
            await s.flush()
            s.add_all([ApplicationWork(application_id=a.id, slot_index=i, title=f"o{i}",
                                       image_url="https://i/o.jpg") for i in range(3)])
            await s.commit()
            return a.id

    aid = h.run(go())

    async def appr():
        async with h.session() as s:
            return await svc.approve_application(s, await svc.get_application_by_id(s, aid), admin)

    profile = h.run(appr())
    assert profile.primary_medium == "Oil" and len(rows(h, Artwork)) == 3


def test_auth_me_reflects_approval_without_relogin(h, api):
    mk_admin(h)
    u = submitted(h, api, 0)
    token = auth(u)  # issued before approval, never refreshed
    me = api.get("/api/v1/auth/me", headers=token).json()
    assert me["artist_status"] == "pending" and me["artist_profile_id"] is None
    profile = approve(h, u)
    me = api.get("/api/v1/auth/me", headers=token).json()
    assert me["artist_status"] == "approved" and me["artist_profile_id"] == str(profile.id)
    assert api.get("/api/v1/me/artist-profile", headers=token).status_code == 200


# ---------- admin panel ----------

@pytest.fixture
def panel(h):
    admin = mk_admin(h)

    async def override_db():
        async with h.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = lambda: admin
    c = TestClient(app)
    yield c
    app.dependency_overrides.clear()


def test_admin_detail_and_list_show_new_fields_escaped(h, api, panel):
    evil = '<script>alert(1)</script>'
    u = submitted(h, api, 2, full_name=f"Eve {evil}", location=evil, primary_medium=evil,
                  statement=evil, contact_email="eve@studio.test")
    aid = rows(h, ArtistApplication)[0].id

    async def poison():
        async with h.session() as s:
            w = (await s.execute(select(ApplicationWork).where(ApplicationWork.slot_index == 1))).scalars().one()
            w.image_url = "javascript:alert(1)"
            w.title = evil
            await s.commit()

    h.run(poison())
    page = panel.get(f"/admin/applications/{aid}").text
    assert "+919876543210" in page and "eve@studio.test" in page and "collector@example.test" in page
    assert "https://img.test/0.jpg" in page
    assert evil not in page and "&lt;script&gt;" in page
    assert 'href="javascript:' not in page and 'src="javascript:' not in page
    listing = panel.get("/admin/applications").text
    assert "+919876543210" in listing and evil not in listing


def test_admin_detail_old_application_and_no_works(h, panel):
    u = mk_user(h)

    async def go():
        async with h.session() as s:
            a = ArtistApplication(user_id=u.id, status=ApplicationStatus.submitted, full_name="Old",
                                  location="Pune", primary_medium="Oil")
            s.add(a)
            await s.commit()
            return a.id

    page = panel.get(f"/admin/applications/{h.run(go())}").text
    assert "Old" in page and "collector@example.test" in page and "No works attached" in page


def test_admin_approve_form_works_without_works(h, api, panel):
    submitted(h, api, 0)
    aid = rows(h, ArtistApplication)[0].id
    page = panel.get(f"/admin/applications/{aid}").text
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    r = panel.post(f"/admin/applications/{aid}/approve", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    assert len(rows(h, ArtistProfile)) == 1


def test_waiting_count_counts_submitted_and_under_review(h, api, panel):
    assert panel.get("/admin/applications/count").json() == {"count": 0}
    submitted(h, api, 0, email="a@x.test")
    draft(api, mk_user(h, "b@x.test"))  # draft does not count
    u3 = submitted(h, api, 1, email="c@x.test")
    assert panel.get("/admin/applications/count").json() == {"count": 2}
    mk_admin_row = rows(h, User, User.is_admin.is_(True))[0]

    async def claim():
        async with h.session() as s:
            a = (await s.execute(select(ArtistApplication).where(ArtistApplication.user_id == u3.id))).scalars().one()
            await svc.claim_application(s, a, mk_admin_row)

    h.run(claim())
    assert panel.get("/admin/applications/count").json() == {"count": 2}
    assert "/admin/applications/count" in panel.get("/admin/applications").text


# ---------- JSON admin API ----------

def test_admin_json_includes_contact_fields(h, api):
    admin = mk_admin(h)
    submitted(h, api, 1, contact_email="x@y.test")
    r = api.get("/api/v1/admin/applications", headers=auth(admin))
    assert r.status_code == 200
    [row] = r.json()
    assert row["phone"] == "+919876543210" and row["contact_email"] == "x@y.test"
    assert row["applicant_email"] == "collector@example.test"
