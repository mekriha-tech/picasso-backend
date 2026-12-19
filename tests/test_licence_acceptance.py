"""Artist licence acceptance (issue #108): "these works are my own and I give Canvico permission to
display and promote them", stored with a timestamp and the terms version."""
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.artist_application import ArtistApplication
from app.models.artist_profile import ArtistProfile
from app.models.artwork import ArtworkStatus
from app.services import licence
from tests.test_artist_identity import api, auth, h, mk_artist, storage  # noqa: F401
from tests.test_admin_artist_edit import panel  # noqa: F401
from tests.test_studio_artworks import BASE, OVERVIEW, mk_art, row

MESSAGE = (
    "Confirm that these works are your own and that you give Canvico permission to display "
    "and promote them."
)


@pytest.fixture
def required(monkeypatch):
    monkeypatch.setattr(settings, "LICENCE_ACCEPTANCE_REQUIRED", True)


def profile(h, pid):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(ArtistProfile).where(ArtistProfile.id == pid))).scalars().one()

    return h.run(go())


def ready_artwork(h, pid):
    return mk_art(h, pid, images=1, description="d", year=2024, medium="Oil",
                  dimensions="10x10", category="Painting")


def test_constants():
    assert licence.LICENCE_REQUIRED_MESSAGE == MESSAGE
    assert licence.LICENCE_TERMS_VERSION and isinstance(licence.LICENCE_TERMS_VERSION, str)


def test_not_enforced_by_default_and_ticking_still_records(h, api):
    uid, pid = mk_artist(h)
    aid = ready_artwork(h, pid)
    r = api.post(f"{BASE}/{aid}/submit", headers=auth(uid))  # no body at all, as before
    assert r.status_code == 200, r.text
    assert profile(h, pid).licence_accepted_at is None

    aid2 = ready_artwork(h, pid)
    r = api.post(f"{BASE}/{aid2}/submit", json={"licence_accepted": True}, headers=auth(uid))
    assert r.status_code == 200, r.text
    p = profile(h, pid)
    assert p.licence_accepted_at is not None
    assert p.licence_terms_version == licence.LICENCE_TERMS_VERSION


@pytest.mark.parametrize("body", [None, {}, {"licence_accepted": False}])
def test_required_blocks_submit_without_a_tick(h, api, required, body):
    uid, pid = mk_artist(h)
    aid = ready_artwork(h, pid)
    r = api.post(f"{BASE}/{aid}/submit", json=body, headers=auth(uid))
    assert r.status_code == 422
    assert r.json() == {"detail": {"licence_accepted": [MESSAGE]}}
    assert row(h, aid).status == ArtworkStatus.draft
    assert profile(h, pid).licence_accepted_at is None


def test_required_accepts_the_tick_once_then_never_asks_again(h, api, required):
    uid, pid = mk_artist(h)
    a, b = ready_artwork(h, pid), ready_artwork(h, pid)
    assert api.post(f"{BASE}/{a}/submit", json={"licence_accepted": True}, headers=auth(uid)).status_code == 200
    first = profile(h, pid).licence_accepted_at
    assert api.post(f"{BASE}/{b}/submit", headers=auth(uid)).status_code == 200
    assert profile(h, pid).licence_accepted_at == first  # not overwritten


def test_new_terms_version_asks_again(h, api, required, monkeypatch):
    uid, pid = mk_artist(h)
    a, b = ready_artwork(h, pid), ready_artwork(h, pid)
    assert api.post(f"{BASE}/{a}/submit", json={"licence_accepted": True}, headers=auth(uid)).status_code == 200
    monkeypatch.setattr(licence, "LICENCE_TERMS_VERSION", "2099-01-01")
    assert api.post(f"{BASE}/{b}/submit", headers=auth(uid)).status_code == 422
    assert api.post(f"{BASE}/{b}/submit", json={"licence_accepted": True}, headers=auth(uid)).status_code == 200
    assert profile(h, pid).licence_terms_version == "2099-01-01"


def test_non_boolean_value_is_a_validation_error(h, api):
    uid, pid = mk_artist(h)
    aid = ready_artwork(h, pid)
    r = api.post(f"{BASE}/{aid}/submit", json={"licence_accepted": "yes"}, headers=auth(uid))
    assert r.status_code == 422


def test_overview_exposes_state(h, api):
    uid, pid = mk_artist(h)
    o = api.get(OVERVIEW, headers=auth(uid)).json()
    assert o["licence_accepted"] is False
    assert o["licence_accepted_at"] is None and o["licence_terms_version"] is None
    assert o["licence_current_terms_version"] == licence.LICENCE_TERMS_VERSION
    api.post(f"{BASE}/{ready_artwork(h, pid)}/submit", json={"licence_accepted": True}, headers=auth(uid))
    o = api.get(OVERVIEW, headers=auth(uid)).json()
    assert o["licence_accepted"] is True
    assert o["licence_accepted_at"] and o["licence_terms_version"] == licence.LICENCE_TERMS_VERSION


# ---------- application ----------

APP = "/api/v1/me/artist-application"


def draft_application(api, uid):
    r = api.post(APP, json={"full_name": "Meera Rao", "phone": "98765 43210"}, headers=auth(uid))
    assert r.status_code == 200, r.text


def mk_applicant(h):
    from app.models.user import User

    async def go():
        async with h.session() as s:
            u = User(email="new@x.test", full_name="Meera")
            s.add(u)
            await s.commit()
            return u.id

    return h.run(go())


def test_application_submit_requires_tick_when_enforced(h, api, required):
    uid = mk_applicant(h)
    draft_application(api, uid)
    r = api.post(f"{APP}/submit", headers=auth(uid))
    assert r.status_code == 422 and r.json() == {"detail": {"licence_accepted": [MESSAGE]}}
    assert api.get(APP, headers=auth(uid)).json()["status"] == "draft"
    r = api.post(f"{APP}/submit", json={"licence_accepted": True}, headers=auth(uid))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["licence_accepted_at"] and body["licence_terms_version"] == licence.LICENCE_TERMS_VERSION


def test_application_submit_unchanged_when_not_enforced(h, api):
    uid = mk_applicant(h)
    draft_application(api, uid)
    r = api.post(f"{APP}/submit", headers=auth(uid))
    assert r.status_code == 200 and r.json()["licence_accepted_at"] is None


def test_acceptance_is_copied_to_the_profile_on_approval(h, api):
    from app.models.user import User
    from app.services import artist_applications as svc

    uid = mk_applicant(h)
    draft_application(api, uid)
    api.post(f"{APP}/submit", json={"licence_accepted": True}, headers=auth(uid))

    async def go():
        async with h.session() as s:
            a = (await s.execute(select(ArtistApplication))).scalars().one()
            admin = User(email="adm@x.test", full_name="Adm", is_admin=True)
            s.add(admin)
            await s.flush()
            p = await svc.approve_application(s, a, admin)
            return p.licence_accepted_at, p.licence_terms_version

    at, version = h.run(go())
    assert at is not None and version == licence.LICENCE_TERMS_VERSION


# ---------- admin ----------

def test_admin_artist_detail_shows_acceptance_read_only(panel):
    uid, pid = panel.artist()
    page = panel.c.get(f"/admin/artists/{pid}/edit").text
    assert "Licence" in page and "Not accepted yet" in page

    async def go():
        async with panel.h.session() as s:
            p = (await s.execute(select(ArtistProfile).where(ArtistProfile.id == pid))).scalars().one()
            licence.record_acceptance(p)
            await s.commit()

    panel.h.run(go())
    page = panel.c.get(f"/admin/artists/{pid}/edit").text
    assert f"terms version {licence.LICENCE_TERMS_VERSION}" in page
    assert 'name="licence' not in page  # no input: read-only
