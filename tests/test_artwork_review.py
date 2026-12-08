"""Artwork approval (issue #59): artists submit, admins price and approve, approved works lock.
SQLite stands in for Postgres, so row locks are emulated in the concurrency test."""
import asyncio
import html
import io
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin_panel.auth import get_session_admin_user
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.exhibition import Exhibition, ExhibitionArtwork
from app.models.user import User
from app.services import artwork_images as images_service
from app.services import studio_artworks as studio
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage
from tests.test_artist_identity import api, auth, h, mk_artist, storage  # noqa: F401
from tests.test_slug_regeneration import ROOT
from tests.test_studio_artworks import (  # noqa: F401
    BASE, OVERVIEW, image_ids, me, mk_art, other, patch, row, upload,
)

PENDING = (
    "This artwork is waiting for review, so it can't be changed. Withdraw it first to make changes."
)
APPROVED_EDIT = (
    "This artwork has been approved, so only its description can be changed. "
    "Contact us to change anything else."
)
APPROVED_PHOTOS = (
    "This artwork has been approved, so its photos can't be changed. Contact us to change them."
)
APPROVED_DELETE = (
    "This artwork has been approved, so you can't delete it. Contact us to have it removed."
)
NEEDS_REVIEW = "This artwork needs approval before it can be published. Submit it for review."
UNAPPROVED_UNLISTED = "This artwork hasn't been approved yet. Contact us to publish it."
PENDING_PUBLISH = (
    "This artwork is already waiting for review. It will be published once it is approved."
)
ALREADY_PENDING = "This artwork is already waiting for review."
SUBMIT_STATE = "Only draft artworks can be submitted for review."
WITHDRAW_STATE = "Only artworks waiting for review can be withdrawn."
SET_PRICE = "Canvico sets the price. Leave it empty."
SET_LISTING = 'Canvico decides whether a work is for sale. Choose "On display".'
REMOVED = "This artwork has been removed and can't be changed."
NEEDS_FIELDS = "Artwork needs a title, year, and medium before it can be published."
NEEDS_IMAGE = "Artwork needs at least one image before it can be published."
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)

APPROVED_STATES = {
    "published": dict(status=ArtworkStatus.published, published_at=WHEN),
    "unlisted_after_publish": dict(status=ArtworkStatus.unlisted, published_at=WHEN),
    "reserved": dict(status=ArtworkStatus.reserved),
    "sold": dict(status=ArtworkStatus.sold, sold=True),
    "back_to_draft": dict(status=ArtworkStatus.draft, published_at=WHEN),
    "resubmitted": dict(status=ArtworkStatus.pending_review, published_at=WHEN),
}


def post(api, aid, who, action):
    return api.post(f"{BASE}/{aid}/{action}", headers=who.h)


def result(r):
    return r.status_code, r.json()["detail"]


def photo_calls(api, aid, who, first, second):
    return [
        api.put(f"{BASE}/{aid}/images/order", json={"image_ids": [second, first]}, headers=who.h),
        api.post(f"{BASE}/{aid}/images/{second}/primary", headers=who.h),
        api.delete(f"{BASE}/{aid}/images/{second}", headers=who.h),
        upload(api, aid, who),
    ]


# ---- submit / withdraw ----

def test_submit_and_withdraw_round_trip(h, api, me):
    aid = mk_art(h, me.pid, images=1, review_note="Crop the photo")
    assert api.get(f"{BASE}/{aid}", headers=me.h).json()["review_note"] == "Crop the photo"
    r = post(api, aid, me, "submit")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["review_note"], body["approved"]) == ("pending_review", None, False)
    assert row(h, aid).published_at is None and row(h, aid).submitted_at is not None
    assert result(post(api, aid, me, "submit")) == (409, ALREADY_PENDING)
    r = post(api, aid, me, "withdraw")
    assert (r.status_code, r.json()["status"]) == (200, "draft")
    assert row(h, aid).submitted_at is None
    assert result(post(api, aid, me, "withdraw")) == (409, WITHDRAW_STATE)


@pytest.mark.parametrize("fields, images, message", [
    ({"year": None}, 1, NEEDS_FIELDS),
    ({"medium": None}, 1, NEEDS_FIELDS),
    ({"title": ""}, 1, NEEDS_FIELDS),
    ({}, 0, NEEDS_IMAGE),
])
def test_submit_needs_the_publish_fields(h, api, me, fields, images, message):
    aid = mk_art(h, me.pid, images=images, **fields)
    assert result(post(api, aid, me, "submit")) == (409, message)
    assert row(h, aid).status == ArtworkStatus.draft


@pytest.mark.parametrize("status", [
    ArtworkStatus.published, ArtworkStatus.reserved, ArtworkStatus.sold, ArtworkStatus.unlisted,
])
def test_only_a_draft_can_be_submitted(h, api, me, status):
    aid = mk_art(h, me.pid, images=1, status=status)
    assert result(post(api, aid, me, "submit")) == (409, SUBMIT_STATE)
    assert result(post(api, aid, me, "withdraw")) == (409, WITHDRAW_STATE)
    assert row(h, aid).status == status


def test_submit_and_withdraw_gates(h, api, me, other):
    theirs = mk_art(h, other.pid, images=1)
    removed = mk_art(h, me.pid, images=1, status=ArtworkStatus.removed)
    for action in ("submit", "withdraw"):
        assert result(post(api, theirs, me, action)) == (404, "Artwork not found")
        assert result(post(api, removed, me, action)) == (409, REMOVED)
        assert api.post(f"{BASE}/{theirs}/{action}").status_code == 401
    assert row(h, theirs).status == ArtworkStatus.draft


# ---- publish ----

def test_artist_cannot_publish_unapproved_work(h, api, me):
    draft = mk_art(h, me.pid, images=1)
    assert result(post(api, draft, me, "publish")) == (409, NEEDS_REVIEW)
    never = mk_art(h, me.pid, images=1, status=ArtworkStatus.unlisted)
    assert result(post(api, never, me, "publish")) == (409, UNAPPROVED_UNLISTED)
    reverted = mk_art(h, me.pid, images=1, published_at=WHEN)
    assert result(post(api, reverted, me, "publish")) == (409, NEEDS_REVIEW)
    pending = mk_art(h, me.pid, images=1, status=ArtworkStatus.pending_review)
    assert result(post(api, pending, me, "publish")) == (409, PENDING_PUBLISH)
    assert [row(h, a).status.value for a in (draft, never, reverted, pending)] == [
        "draft", "unlisted", "draft", "pending_review"]


def test_approved_work_can_be_unlisted_and_republished(h, api, me):
    aid = mk_art(h, me.pid, images=1, status=ArtworkStatus.published, published_at=WHEN)
    assert post(api, aid, me, "unlist").json()["status"] == "unlisted"
    r = post(api, aid, me, "publish")
    assert (r.status_code, r.json()["status"], r.json()["approved"]) == (200, "published", True)


def test_approval_survives_unlisting_a_public_work_without_a_publish_date(h, api, me):
    aid = mk_art(h, me.pid, images=1, status=ArtworkStatus.published)  # no published_at
    r = post(api, aid, me, "unlist")
    assert (r.status_code, r.json()["approved"]) == (200, True)
    assert result(api.delete(f"{BASE}/{aid}", headers=me.h)) == (409, APPROVED_DELETE)
    assert post(api, aid, me, "publish").status_code == 200


# ---- price and listing type are admin-only ----

@pytest.mark.parametrize("payload, errors", [
    ({"listing_type": "sale", "price": "16000"}, {"listing_type": [SET_LISTING], "price": [SET_PRICE]}),
    ({"price": "10"}, {"price": [SET_PRICE]}),
    ({"listing_type": "sale"}, {"listing_type": [SET_LISTING]}),
    ({"listing_type": "auction"}, {"listing_type": [SET_LISTING]}),
    ({"price": "not a number"}, {"price": [SET_PRICE]}),
])
def test_artist_cannot_set_price_or_listing_type(h, api, me, payload, errors):
    assert result(api.post(BASE, headers=me.h, json={"title": "t", **payload})) == (422, errors)
    aid = mk_art(h, me.pid)
    assert result(patch(api, aid, me, **payload)) == (422, errors)
    assert (row(h, aid).listing_type, row(h, aid).price) == (ListingType.display, None)


@pytest.mark.parametrize("payload", [
    {}, {"listing_type": "display"}, {"price": None}, {"price": ""},
    {"listing_type": None, "price": None}, {"listing_type": "display", "price": None},
])
def test_display_or_omitted_stays_valid(h, api, me, payload):
    r = api.post(BASE, headers=me.h, json={"title": "t", **payload})
    assert r.status_code == 201, r.text
    assert (r.json()["listing_type"], r.json()["price"]) == ("display", None)
    # on a work an admin priced, none of these may change the price or the type
    aid = mk_art(h, me.pid, listing_type=ListingType.sale, price=Decimal("500"))
    r = patch(api, aid, me, description="story", **payload)
    assert r.status_code == 200, r.text
    assert (r.json()["listing_type"], r.json()["price"]) == ("sale", "500.00")


def test_echoing_the_current_price_and_type_is_not_a_change(h, api, me):
    aid = mk_art(h, me.pid, listing_type=ListingType.sale, price=Decimal("500"))
    r = patch(api, aid, me, listing_type="sale", price="500", title="Renamed")
    assert (r.status_code, r.json()["title"], r.json()["price"]) == (200, "Renamed", "500.00")
    assert result(patch(api, aid, me, price="501")) == (422, {"price": [SET_PRICE]})


# ---- locks ----

def test_pending_work_is_frozen_but_deletable(h, api, me, storage):
    aid = mk_art(h, me.pid, images=2, status=ArtworkStatus.pending_review, description="d")
    first, second = image_ids(h, aid)
    for changes in ({"description": "x"}, {"title": "x"}, {"price": "5"}, {"year": None}):
        assert result(patch(api, aid, me, **changes)) == (409, PENDING), changes
    for r in photo_calls(api, aid, me, first, second):
        assert result(r) == (409, PENDING), r.request.url
    assert image_ids(h, aid) == [first, second] and not storage.objects and not storage.deleted
    # re-sending what is already there is not an edit
    assert patch(api, aid, me, title="Blue Hour", description="d", year=2024).status_code == 200
    assert api.delete(f"{BASE}/{aid}", headers=me.h).status_code == 204
    assert row(h, aid).deleted_at is not None


@pytest.mark.parametrize("state", APPROVED_STATES)
def test_approved_work_is_locked(h, api, me, storage, state):
    aid = mk_art(h, me.pid, images=2, **APPROVED_STATES[state])
    first, second = image_ids(h, aid)
    pending = state == "resubmitted"
    assert api.get(f"{BASE}/{aid}", headers=me.h).json()["approved"] is True
    assert result(api.delete(f"{BASE}/{aid}", headers=me.h)) == (409, APPROVED_DELETE)
    for r in photo_calls(api, aid, me, first, second):
        assert result(r) == (409, APPROVED_PHOTOS), r.request.url
    for changes in (
        {"title": "X"}, {"year": 2000}, {"year": None}, {"medium": "Ink"}, {"dimensions": "1x1"},
        {"width_cm": "5"}, {"height_cm": "5"}, {"category": "c"}, {"title": ""},
        {"description": "ok", "title": "X"},
    ):
        expected = PENDING if pending else APPROVED_EDIT
        assert result(patch(api, aid, me, **changes)) == (409, expected), changes
    r = patch(api, aid, me, description="story", title="Blue Hour", year=2024)
    if pending:  # nothing at all changes while it is in review
        assert result(r) == (409, PENDING)
    else:
        assert (r.status_code, r.json()["description"]) == (200, "story")
    art = row(h, aid)
    assert (art.title, art.slug.startswith("s-"), art.deleted_at) == ("Blue Hour", True, None)
    assert image_ids(h, aid) == [first, second] and not storage.objects and not storage.deleted


def test_unapproved_work_stays_fully_editable(h, api, me):
    for status in (ArtworkStatus.draft, ArtworkStatus.unlisted):
        aid = mk_art(h, me.pid, images=2, status=status)
        first, second = image_ids(h, aid)
        assert patch(api, aid, me, title="New", year=2001).status_code == 200
        assert [r.status_code for r in photo_calls(api, aid, me, first, second)] == [200, 200, 204, 201]
        assert api.delete(f"{BASE}/{aid}", headers=me.h).status_code == 204


def test_overview_and_list_expose_review_state(h, api, me):
    mk_art(h, me.pid, status=ArtworkStatus.pending_review)
    mk_art(h, me.pid, review_note="Retake the photo")
    body = api.get(OVERVIEW, headers=me.h).json()
    assert body["by_status"]["pending_review"] == 1 and body["total"] == 2
    items = api.get(BASE, headers=me.h).json()["items"]
    assert {(i["status"], i["review_note"], i["approved"]) for i in items} == {
        ("pending_review", None, False), ("draft", "Retake the photo", False)}


def test_pending_work_is_never_public(h, api, me):
    aid = mk_art(h, me.pid, images=1, slug="secret", status=ArtworkStatus.pending_review)

    async def gallery():
        async with h.session() as s:
            ex = Exhibition(title="Room", slug="room", viewer_kind="first_party", is_published=True)
            s.add(ex)
            await s.flush()
            s.add(ExhibitionArtwork(exhibition_id=ex.id, artwork_id=aid))
            await s.commit()

    h.run(gallery())
    for headers in ({}, me.h):
        assert api.get("/api/v1/artworks", headers=headers).json()["items"] == []
        assert api.get("/api/v1/artworks/secret", headers=headers).status_code == 404
        featured = api.get("/api/v1/artworks/featured", headers=headers).json()
        assert featured == {"sale": [], "auction": [], "display": []}
        assert api.get("/api/v1/artists", headers=headers).json()["items"] == []
        assert api.get("/api/v1/artists/artist-one", headers=headers).json()["works"] == []
        assert api.get("/api/v1/exhibitions/room", headers=headers).json()["artworks"] == []


# ---- races ----

def test_upload_cannot_slip_in_after_a_concurrent_submit(h, me):
    """Row lock emulated (SQLite has no FOR UPDATE): whoever locks second sees the first one's
    committed state, so an upload queued behind a submit is refused."""
    aid = mk_art(h, me.pid, images=1)
    row_lock = asyncio.Lock()

    class LockingSession(AsyncSession):
        holds = False

        async def execute(self, statement, *args, **kwargs):
            if getattr(statement, "_for_update_arg", None) is not None and not self.holds:
                await row_lock.acquire()
                self.holds = True
            value = await super().execute(statement, *args, **kwargs)
            await asyncio.sleep(0)
            return value

        def _release(self):
            if self.holds:
                self.holds = False
                row_lock.release()

        async def commit(self):
            try:
                await super().commit()
            finally:
                self._release()

        async def rollback(self):
            try:
                await super().rollback()
            finally:
                self._release()

    maker = async_sessionmaker(h.engine, expire_on_commit=False, class_=LockingSession)
    st = InMemoryStorage()

    async def submit():
        async with maker() as s:
            await studio.submit_own_artwork(s, me.pid, aid)

    async def add():
        async with maker() as s:
            await images_service.add_image(s, st, aid, make_image_bytes(), owner_id=me.pid)

    async def go():
        first = asyncio.create_task(submit())
        while not row_lock.locked():
            await asyncio.sleep(0)
        with pytest.raises(images_service.ArtworkLockedError):
            await add()
        await first

    h.run(go())
    assert len(image_ids(h, aid)) == 1 and not st.objects


# ---- admin review queue ----

class Admin:
    def __init__(self, client, harness):
        self.c, self.h = client, harness

    def token(self):
        return re.search(r'name="csrf_token" value="([^"]+)"', self.c.get("/admin/reviews").text)

    def csrf(self):
        page = self.c.get("/admin/artworks/new").text
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def page(self, path):
        return html.unescape(self.c.get(path).text)

    def seen(self, aid):
        return re.search(r'name="seen" value="([^"]*)"', self.c.get(f"/admin/reviews/{aid}").text).group(1)

    def post(self, aid, action, token=True, **data):
        data.setdefault("seen", self.seen(aid) if "seen" not in data else data["seen"])
        if token:
            data["csrf_token"] = self.csrf()
        return self.c.post(f"/admin/reviews/{aid}/{action}", data=data, follow_redirects=False)

    def audit(self):
        async def go():
            async with self.h.session() as s:
                return list((await s.execute(select(AdminAuditLog))).scalars().all())

        return self.h.run(go())


@pytest.fixture
def admin(h, api):
    async def make():
        async with h.session() as s:
            user = User(email="boss@x.test", full_name="Boss", is_admin=True)
            s.add(user)
            await s.commit()
            return user

    user = h.run(make())
    app.dependency_overrides[get_session_admin_user] = lambda: user
    return Admin(api, h)


def submitted(h, me, **fields):
    aid = mk_art(h, me.pid, images=1, **fields)

    async def go():
        async with h.session() as s:
            await studio.submit_own_artwork(s, me.pid, aid)

    h.run(go())
    return aid


def test_queue_lists_pending_works_with_a_count(h, me, admin):
    a = submitted(h, me, title="First in")
    b = submitted(h, me, title="Second in")
    mk_art(h, me.pid, title="Just a draft")
    mk_art(h, me.pid, title="Deleted", status=ArtworkStatus.pending_review, deleted_at=WHEN)
    page = admin.page("/admin/reviews")
    assert "2 waiting" in page and page.index("First in") < page.index("Second in")
    assert "Just a draft" not in page and "Deleted" not in page
    assert f"/admin/reviews/{a}" in page and f"/admin/reviews/{b}" in page
    listing = admin.page("/admin/artworks")
    assert 'href="/admin/reviews"' in listing and "2 waiting" in listing
    detail = admin.page(f"/admin/reviews/{a}")
    assert "First in" in detail and "Artist One" in detail and "<img" in detail
    assert f"/admin/reviews/{a}" in admin.page(f"/admin/artworks/{a}/edit")


@pytest.mark.parametrize("listing_type, price, expected", [
    ("sale", "16000", Decimal("16000.00")),
    ("display", "", None),
])
def test_approve_prices_publishes_and_audits(h, api, me, admin, listing_type, price, expected):
    aid = submitted(h, me)
    r = admin.post(aid, "approve", listing_type=listing_type, price=price)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/reviews?notice=")
    art = row(h, aid)
    assert (art.status, art.listing_type.value, art.price) == (
        ArtworkStatus.published, listing_type, expected)
    assert art.published_at is not None and art.review_note is None and art.submitted_at is None
    [entry] = admin.audit()
    assert (entry.action, entry.artwork_id, entry.actor_email, entry.target_email,
            entry.target_user_id) == ("artwork_approved", aid, "boss@x.test", "a@x.test", me.uid)
    assert api.get(f"/api/v1/artworks/{art.slug}", headers=me.h).status_code == 200


@pytest.mark.parametrize("data, message", [
    ({"listing_type": "sale", "price": ""}, "A price is required for items listed for sale."),
    ({"listing_type": "display", "price": "5"}, "Items on display only can't have a price."),
    ({"listing_type": "sale", "price": "-1"}, "Price must be greater than 0."),
    ({"listing_type": "auction", "price": ""}, "Auction listings can't be created here yet."),
])
def test_approve_enforces_rule_8(h, me, admin, data, message):
    aid = submitted(h, me)
    r = admin.post(aid, "approve", **data)
    assert r.status_code == 422 and message in html.unescape(r.text)
    art = row(h, aid)
    assert (art.status, art.price, art.listing_type) == (
        ArtworkStatus.pending_review, None, ListingType.display)
    assert admin.audit() == []


def test_approve_enforces_rule_10(h, me, admin):
    aid = mk_art(h, me.pid, status=ArtworkStatus.pending_review)  # no image
    r = admin.post(aid, "approve", listing_type="sale", price="10")
    assert r.status_code == 422 and NEEDS_IMAGE in html.unescape(r.text)
    assert (row(h, aid).status, row(h, aid).price) == (ArtworkStatus.pending_review, None)


def test_send_back_with_a_note(h, api, me, admin):
    aid = submitted(h, me)
    for note in ("", "   ", "x" * 1001):
        r = admin.post(aid, "send-back", note=note)
        assert r.status_code == 422, note
    assert row(h, aid).status == ArtworkStatus.pending_review
    r = admin.post(aid, "send-back", note="  Please retake the photo.  ")
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/reviews?notice=")
    body = api.get(f"{BASE}/{aid}", headers=me.h).json()
    assert (body["status"], body["review_note"]) == ("draft", "Please retake the photo.")
    [entry] = admin.audit()
    assert (entry.action, entry.artwork_id) == ("artwork_sent_back", aid)
    # the note goes away when the artist resubmits
    assert post(api, aid, me, "submit").json()["review_note"] is None


@pytest.mark.parametrize("action, data", [
    ("approve", {"listing_type": "display", "price": ""}),
    ("send-back", {"note": "n"}),
])
def test_review_actions_refuse_stale_pages(h, api, me, admin, action, data):
    aid = submitted(h, me)
    seen = admin.seen(aid)
    post(api, aid, me, "withdraw")
    r = admin.c.post(f"/admin/reviews/{aid}/{action}", follow_redirects=False,
                     data={**data, "seen": seen, "csrf_token": admin.csrf()})
    assert r.status_code == 303 and "no%20longer%20waiting" in r.headers["location"]
    post(api, aid, me, "submit")  # resubmitted: the admin has not seen this version
    r = admin.c.post(f"/admin/reviews/{aid}/{action}", follow_redirects=False,
                     data={**data, "seen": seen, "csrf_token": admin.csrf()})
    assert r.status_code == 303 and "submitted%20this%20artwork%20again" in r.headers["location"]
    assert row(h, aid).status == ArtworkStatus.pending_review and admin.audit() == []


def test_review_posts_need_csrf(h, me, admin):
    aid = submitted(h, me)
    admin.csrf()
    for action in ("approve", "send-back"):
        for extra in ({}, {"csrf_token": "forged"}):
            r = admin.c.post(f"/admin/reviews/{aid}/{action}", follow_redirects=False,
                             data={"note": "n", "listing_type": "display", **extra})
            assert r.status_code == 403
    assert row(h, aid).status == ArtworkStatus.pending_review


def test_review_pages_need_an_admin_session():
    app.dependency_overrides.clear()
    c = TestClient(app)
    aid = uuid.uuid4()
    for method, path in (("get", "/admin/reviews"), ("get", f"/admin/reviews/{aid}")):
        r = getattr(c, method)(path, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/admin/login")
    for action in ("approve", "send-back"):
        r = c.post(f"/admin/reviews/{aid}/{action}", follow_redirects=False)
        assert r.status_code in (303, 403)


def test_review_of_a_missing_artwork_redirects(admin):
    r = admin.c.get(f"/admin/reviews/{uuid.uuid4()}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/reviews?error=")


# ---- other admin paths ----

def test_admin_can_publish_a_pending_work_directly(h, api, me, admin):
    boss = admin_headers(h)
    aid = submitted(h, me)
    listed = api.get("/api/v1/admin/artworks?status=pending_review", headers=boss).json()
    assert [a["id"] for a in listed] == [str(aid)]
    r = api.patch(f"/api/v1/admin/artworks/{aid}", json={"status": "published"}, headers=boss)
    assert (r.status_code, r.json()["status"]) == (200, "published")
    assert row(h, aid).published_at is not None and row(h, aid).submitted_at is None


def test_admin_status_change_clears_the_note(h, api, me):
    boss = admin_headers(h)
    aid = mk_art(h, me.pid, images=1, review_note="old note")
    api.patch(f"/api/v1/admin/artworks/{aid}", json={"status": "draft"}, headers=boss)
    assert row(h, aid).review_note == "old note"
    api.patch(f"/api/v1/admin/artworks/{aid}", json={"status": "published"}, headers=boss)
    assert row(h, aid).review_note is None


def test_admin_keeps_full_control_of_locked_works(h, api, me, storage):
    boss = admin_headers(h)
    for status in (ArtworkStatus.pending_review, ArtworkStatus.published):
        aid = mk_art(h, me.pid, images=2, status=status)
        second = image_ids(h, aid)[1]
        r = api.delete(f"/api/v1/admin/artworks/{aid}/images/{second}", headers=boss)
        assert r.status_code == 204


def admin_headers(h):
    async def go():
        async with h.session() as s:
            user = User(email=f"{uuid.uuid4().hex}@admin.test", full_name="Adm", is_admin=True)
            s.add(user)
            await s.commit()
            return user.id

    return auth(h.run(go()))


def test_bulk_grid_lists_drafts_only(h, me, admin):
    mk_art(h, me.pid, title="Waiting one", status=ArtworkStatus.pending_review)
    mk_art(h, me.pid, title="Plain draft")
    page = admin.page(f"/admin/artists/{me.pid}/bulk-artworks/review")
    assert "Plain draft" in page and "Waiting one" not in page


# ---- migration ----

def test_migration_adds_the_enum_value_outside_a_transaction():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1
    buffer = io.StringIO()
    config.output_buffer = buffer
    command.upgrade(config, "e2a7c4f9b6d1:a7d3c9e5b1f4", sql=True)
    sql = buffer.getvalue()
    statement = (
        "ALTER TYPE artwork_status ADD VALUE IF NOT EXISTS 'pending_review' AFTER 'draft'"
    )
    before = sql[: sql.index(statement)]
    assert before.rstrip().endswith("COMMIT;")
    for column in ("review_note", "submitted_at", "artwork_id"):
        assert f"ADD COLUMN {column}" in sql
