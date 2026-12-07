"""Artist Studio (issues #42 and #49): the artist's own artworks and their images.
SQLite stands in for Postgres (no Postgres is reachable in dev), so row locks are emulated in the
concurrency test and the emitted lock statement is checked against the Postgres dialect."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import app
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.user import ArtistStatus
from app.services import artwork_images as images_service
from app.services.storage import UnconfiguredStorage, get_image_storage
from tests.conftest import make_image_bytes
from tests.fakes import InMemoryStorage
# fixtures (h, storage, api) and user helpers; importing also registers the SQLite type shims
from tests.test_artist_identity import api, auth, h, mk_artist, storage  # noqa: F401

BASE = "/api/v1/studio/artworks"
OVERVIEW = "/api/v1/studio/overview"
CARD_KEYS = {"id", "title", "slug", "listing_type", "status", "primary_image_url",
             "primary_preview_url", "created_at"}
DETAIL_KEYS = {
    "id", "slug", "title", "description", "year", "medium", "dimensions", "width_cm",
    "height_cm", "category", "listing_type", "price", "status", "sold", "primary_image_url",
    "primary_preview_url",
    "created_at", "updated_at",
}
LOCKED = "Sold or reserved artworks can't change title, price or listing type."
REMOVED = "This artwork has been removed and can't be changed."
AUCTION = "Auction listings can't be created here yet."


@pytest.fixture
def me(h):
    uid, pid = mk_artist(h)
    return type("Me", (), {"uid": uid, "pid": pid, "h": auth(uid)})


@pytest.fixture
def other(h):
    uid, pid = mk_artist(h, email="b@x.test", name="Artist Two")
    return type("Other", (), {"uid": uid, "pid": pid, "h": auth(uid)})


def mk_art(h, artist_id, *, images=0, **fields):
    values = dict(
        title="Blue Hour", slug=f"s-{uuid.uuid4().hex[:8]}", year=2024, medium="Oil",
        listing_type=ListingType.display, status=ArtworkStatus.draft,
    )
    values.update(fields)

    async def go():
        async with h.session() as s:
            a = Artwork(artist_id=artist_id, **values)
            s.add(a)
            await s.flush()
            for n in range(images):
                s.add(ArtworkImage(artwork_id=a.id, url=f"https://x/{a.id}/{n}.webp",
                                   sort_order=n, is_primary=n == 0))
            await s.commit()
            return a.id

    return h.run(go())


def row(h, aid):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()

    return h.run(go())


def image_ids(h, aid):
    async def go():
        async with h.session() as s:
            return [str(i.id) for i in await images_service.list_images(s, aid)]

    return h.run(go())


def upload(api, aid, who, *datas, **form):
    datas = datas or (make_image_bytes(),)
    files = [("files", (f"p{n}.jpg", d, "image/jpeg")) for n, d in enumerate(datas)]
    return api.post(f"{BASE}/{aid}/images", files=files, data=form, headers=who.h)


# ---- gate ----

def all_routes():
    a, i = uuid.uuid4(), uuid.uuid4()
    return [
        ("GET", OVERVIEW, {}),
        ("GET", BASE, {}),
        ("POST", BASE, {"json": {"title": "x"}}),
        ("GET", f"{BASE}/{a}", {}),
        ("PATCH", f"{BASE}/{a}", {"json": {"title": "x"}}),
        ("DELETE", f"{BASE}/{a}", {}),
        ("POST", f"{BASE}/{a}/publish", {}),
        ("POST", f"{BASE}/{a}/unlist", {}),
        ("GET", f"{BASE}/{a}/images", {}),
        ("POST", f"{BASE}/{a}/images", {"files": [("files", ("a.jpg", b"x", "image/jpeg"))]}),
        ("PUT", f"{BASE}/{a}/images/order", {"json": {"image_ids": []}}),
        ("POST", f"{BASE}/{a}/images/{i}/primary", {}),
        ("DELETE", f"{BASE}/{a}/images/{i}", {}),
    ]


def assert_all(api, headers, status, detail):
    for method, url, kw in all_routes():
        r = api.request(method, url, headers=headers, **kw)
        assert (r.status_code, r.json()["detail"]) == (status, detail), (method, url, r.text)


def test_anonymous_is_401_everywhere(api):
    assert_all(api, {}, 401, "Not authenticated")


@pytest.mark.parametrize("state", [ArtistStatus.none, ArtistStatus.pending, ArtistStatus.rejected])
def test_non_artists_are_403(h, api, state):
    uid, _ = mk_artist(h, status=state, profile=False)
    assert_all(api, auth(uid), 403, "Artist access required")


def test_deactivated_artist_is_401(h, api):
    uid, _ = mk_artist(h, active=False)
    assert_all(api, auth(uid), 401, "Not authenticated")


def test_must_change_password_is_403(h, api):
    uid, _ = mk_artist(h, must_change=True)
    assert_all(api, auth(uid), 403, "password_change_required")


def test_approved_without_profile_is_404(h, api):
    uid, _ = mk_artist(h, profile=False)
    assert_all(api, auth(uid), 404, "Artist profile not found")


# ---- isolation ----

def test_other_artists_artwork_is_404_and_untouched(h, api, me, other, storage):
    aid = mk_art(h, other.pid, images=2, status=ArtworkStatus.published)
    first, second = image_ids(h, aid)
    calls = [
        ("GET", f"{BASE}/{aid}", {}),
        ("PATCH", f"{BASE}/{aid}", {"json": {"title": "Mine now"}}),
        ("DELETE", f"{BASE}/{aid}", {}),
        ("POST", f"{BASE}/{aid}/publish", {}),
        ("POST", f"{BASE}/{aid}/unlist", {}),
        ("GET", f"{BASE}/{aid}/images", {}),
        ("POST", f"{BASE}/{aid}/images",
         {"files": [("files", ("a.jpg", make_image_bytes(), "image/jpeg"))]}),
        ("PUT", f"{BASE}/{aid}/images/order", {"json": {"image_ids": [second, first]}}),
        ("POST", f"{BASE}/{aid}/images/{second}/primary", {}),
        ("DELETE", f"{BASE}/{aid}/images/{second}", {}),
    ]
    for method, url, kw in calls:
        r = api.request(method, url, headers=me.h, **kw)
        assert (r.status_code, r.json()) == (404, {"detail": "Artwork not found"}), (method, url)
    art = row(h, aid)
    assert (art.title, art.status, art.deleted_at) == ("Blue Hour", ArtworkStatus.published, None)
    assert image_ids(h, aid) == [first, second] and not storage.objects
    assert api.get(BASE, headers=me.h).json()["items"] == []
    assert api.get(OVERVIEW, headers=me.h).json()["total"] == 0


def test_image_of_another_artwork_cannot_be_reached_through_mine(h, api, me, other):
    mine = mk_art(h, me.pid, images=1)
    theirs = mk_art(h, other.pid, images=2)
    foreign = image_ids(h, theirs)[1]
    assert api.delete(f"{BASE}/{mine}/images/{foreign}", headers=me.h).status_code == 404
    assert api.post(f"{BASE}/{mine}/images/{foreign}/primary", headers=me.h).status_code == 404
    assert len(image_ids(h, theirs)) == 2


# ---- create ----

def test_create_makes_a_draft_for_the_caller_and_ignores_protected_fields(h, api, me, other):
    r = api.post(BASE, headers=me.h, json={
        "title": " Blue Hour ", "artist_id": str(other.pid), "status": "published", "sold": True,
        "sold_price": "5.00", "is_featured": True, "listing_type": "sale", "price": "16000",
        "width_cm": "60", "height_cm": "90.5", "year": 2024, "medium": "Oil on canvas",
        "description": "d", "dimensions": "60 x 90 cm", "category": "Landscape",
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == DETAIL_KEYS
    assert (body["title"], body["slug"], body["status"], body["sold"]) == (
        "Blue Hour", "blue-hour", "draft", False)
    assert (body["price"], body["width_cm"], body["height_cm"]) == ("16000.00", "60.00", "90.50")
    art = row(h, uuid.UUID(body["id"]))
    assert art.artist_id == me.pid and art.sold_price is None and art.price == Decimal("16000.00")


def test_create_defaults_to_display_and_unique_slug(api, me):
    first = api.post(BASE, headers=me.h, json={"title": "Dusk"})
    second = api.post(BASE, headers=me.h, json={"title": "Dusk"})
    assert first.json()["listing_type"] == "display" and first.json()["price"] is None
    assert second.json()["slug"] == "dusk-2"


@pytest.mark.parametrize("payload, field, message", [
    ({}, "title", "Give the artwork a title."),
    ({"title": "  "}, "title", "Give the artwork a title."),
    ({"title": "t", "listing_type": "sale"}, "price",
     "A price is required for items listed for sale."),
    ({"title": "t", "listing_type": "sale", "price": "0"}, "price", "Price must be greater than 0."),
    ({"title": "t", "listing_type": "sale", "price": "1.005"}, "price",
     "Price can have at most 2 decimal places."),
    ({"title": "t", "price": "10"}, "price", "Items on display only can't have a price."),
    ({"title": "t", "listing_type": "auction"}, "listing_type", AUCTION),
    ({"title": "t", "listing_type": "rent"}, "listing_type", "Choose a listing type."),
    ({"title": "t", "year": 3}, "year", None),
])
def test_create_validation(api, me, payload, field, message):
    r = api.post(BASE, headers=me.h, json=payload)
    assert r.status_code == 422, r.text
    errors = r.json()["detail"]
    assert field in errors and isinstance(errors[field], list)
    if message:
        assert errors[field] == [message]


def test_money_must_be_sent_as_a_string(api, me):
    r = api.post(BASE, headers=me.h, json={"title": "t", "listing_type": "sale", "price": 10.5})
    assert r.status_code == 422


# ---- read (#49) ----

def test_get_one_returns_exactly_the_documented_fields(h, api, me):
    aid = mk_art(h, me.pid, listing_type=ListingType.sale, price=Decimal("16000"),
                 width_cm=Decimal("60"), height_cm=Decimal("90"), status=ArtworkStatus.unlisted)
    body = api.get(f"{BASE}/{aid}", headers=me.h).json()
    assert set(body) == DETAIL_KEYS
    assert (body["price"], body["width_cm"], body["height_cm"]) == ("16000.00", "60.00", "90.00")
    assert (body["status"], body["description"], body["sold"]) == ("unlisted", None, False)


def test_get_one_404_for_deleted_and_unknown(h, api, me):
    aid = mk_art(h, me.pid, deleted_at=datetime.now(timezone.utc))
    assert api.get(f"{BASE}/{aid}", headers=me.h).status_code == 404
    assert api.get(f"{BASE}/{uuid.uuid4()}", headers=me.h).status_code == 404


# ---- list and overview ----

def at(n):
    return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=n)


def test_list_newest_first_filtered_and_paginated(h, api, me, other):
    old = mk_art(h, me.pid, created_at=at(1), status=ArtworkStatus.sold, sold=True)
    sale = mk_art(h, me.pid, created_at=at(2), listing_type=ListingType.sale, price=Decimal("5"))
    new = mk_art(h, me.pid, created_at=at(3), status=ArtworkStatus.removed)
    mk_art(h, me.pid, created_at=at(4), deleted_at=at(5))
    mk_art(h, other.pid, created_at=at(6))

    body = api.get(BASE, headers=me.h).json()
    assert [i["id"] for i in body["items"]] == [str(new), str(sale), str(old)]
    assert set(body["items"][0]) == CARD_KEYS and body["next_cursor"] is None

    only = api.get(f"{BASE}?listing_type=sale", headers=me.h).json()["items"]
    assert [i["id"] for i in only] == [str(sale)]
    assert api.get(f"{BASE}?listing_type=nope", headers=me.h).status_code == 422

    page = api.get(f"{BASE}?limit=2", headers=me.h).json()
    assert [i["id"] for i in page["items"]] == [str(new), str(sale)]
    rest = api.get(BASE, params={"limit": 2, "cursor": page["next_cursor"]}, headers=me.h).json()
    assert [i["id"] for i in rest["items"]] == [str(old)] and rest["next_cursor"] is None
    bad = api.get(f"{BASE}?cursor=garbage", headers=me.h)
    assert (bad.status_code, bad.json()["detail"]) == (400, "Invalid cursor")


def test_overview(h, api, me, other):
    ids = [mk_art(h, me.pid, created_at=at(n)) for n in range(5)]
    newest = mk_art(h, me.pid, created_at=at(9), status=ArtworkStatus.published,
                    listing_type=ListingType.sale, price=Decimal("5"))
    mk_art(h, me.pid, deleted_at=at(1))
    mk_art(h, other.pid)
    body = api.get(OVERVIEW, headers=me.h).json()
    assert body["total"] == 6
    assert body["by_status"] == {"draft": 5, "published": 1, "reserved": 0, "sold": 0,
                                 "unlisted": 0, "removed": 0}
    assert body["by_listing_type"] == {"sale": 1, "auction": 0, "display": 5}
    assert [i["id"] for i in body["recent"]] == [str(i) for i in [newest, *ids[:0:-1]]]
    assert set(body["recent"][0]) == CARD_KEYS


# ---- edit ----

def patch(api, aid, who, **changes):
    return api.patch(f"{BASE}/{aid}", json=changes, headers=who.h)


def test_patch_changes_only_sent_fields(h, api, me, other):
    aid = mk_art(h, me.pid, slug="keep", description="old", category="Landscape")
    r = patch(api, aid, me, title="New", width_cm="10", status="published", sold=True,
              artist_id=str(other.pid), sold_price="1")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["title"], body["slug"], body["description"], body["category"]) == (
        "New", "new", "old", "Landscape")
    assert (body["width_cm"], body["status"], body["sold"]) == ("10.00", "draft", False)
    assert row(h, aid).artist_id == me.pid
    assert patch(api, aid, me, description=None).json()["description"] is None


def test_listing_type_cycle(h, api, me):
    aid = mk_art(h, me.pid)
    r = patch(api, aid, me, listing_type="sale")
    assert r.json()["detail"] == {"price": ["A price is required for items listed for sale."]}
    r = patch(api, aid, me, listing_type="sale", price="500")
    assert (r.json()["listing_type"], r.json()["price"]) == ("sale", "500.00")
    # switching to display drops the old price without the client having to clear it
    r = patch(api, aid, me, listing_type="display")
    assert (r.status_code, r.json()["price"]) == (200, None)
    r = patch(api, aid, me, price="5")
    assert r.status_code == 422
    r = patch(api, aid, me, listing_type="auction")
    assert (r.status_code, r.json()["detail"]) == (422, {"listing_type": [AUCTION]})


def test_published_artwork_cannot_lose_publish_fields(h, api, me):
    aid = mk_art(h, me.pid, status=ArtworkStatus.published, images=1)
    for changes in ({"year": None}, {"medium": ""}, {"title": ""}):
        assert patch(api, aid, me, **changes).status_code == 422, changes
    assert row(h, aid).year == 2024


@pytest.mark.parametrize("fields", [
    {"status": ArtworkStatus.reserved, "listing_type": ListingType.sale, "price": Decimal("100")},
    {"status": ArtworkStatus.sold, "sold": True, "sold_price": Decimal("100")},
    {"status": ArtworkStatus.unlisted, "sold": True},
])
def test_sold_or_reserved_locks_price_type_and_title(h, api, me, fields):
    aid = mk_art(h, me.pid, images=1, **fields)
    other_type = "display" if fields.get("listing_type") == ListingType.sale else "sale"
    for changes in ({"title": "X"}, {"price": "999"}, {"listing_type": other_type}):
        r = patch(api, aid, me, **changes)
        assert (r.status_code, r.json()["detail"]) == (409, LOCKED), changes
    current = api.get(f"{BASE}/{aid}", headers=me.h).json()
    # a form that re-sends unchanged values while editing the story is fine
    r = patch(api, aid, me, title=current["title"], price=current["price"],
              listing_type=current["listing_type"], description="story")
    assert (r.status_code, r.json()["description"]) == (200, "story")


# ---- publish / unlist ----

def test_publish_requires_year_medium_and_image(h, api, me):
    for fields, images, message in (
        ({"year": None}, 1, "Artwork needs a title, year, and medium before it can be published."),
        ({"medium": None}, 1, "Artwork needs a title, year, and medium before it can be published."),
        ({"title": ""}, 1, "Artwork needs a title, year, and medium before it can be published."),
        ({}, 0, "Artwork needs at least one image before it can be published."),
    ):
        aid = mk_art(h, me.pid, images=images, **fields)
        r = api.post(f"{BASE}/{aid}/publish", headers=me.h)
        assert (r.status_code, r.json()["detail"]) == (409, message)
        assert row(h, aid).status == ArtworkStatus.draft


def test_publish_unlist_round_trip(h, api, me):
    aid = mk_art(h, me.pid, images=1)
    r = api.post(f"{BASE}/{aid}/publish", headers=me.h)
    assert (r.status_code, r.json()["status"]) == (200, "published") and set(r.json()) == DETAIL_KEYS
    assert row(h, aid).published_at is not None
    assert api.post(f"{BASE}/{aid}/publish", headers=me.h).status_code == 409
    r = api.post(f"{BASE}/{aid}/unlist", headers=me.h)
    assert (r.status_code, r.json()["status"]) == (200, "unlisted")
    r = api.post(f"{BASE}/{aid}/unlist", headers=me.h)
    assert (r.status_code, r.json()["detail"]) == (409, "Only published artworks can be unlisted.")
    assert api.post(f"{BASE}/{aid}/publish", headers=me.h).json()["status"] == "published"


@pytest.mark.parametrize("state", [ArtworkStatus.reserved, ArtworkStatus.sold])
def test_cannot_publish_or_unlist_reserved_or_sold(h, api, me, state):
    aid = mk_art(h, me.pid, images=1, status=state)
    for action in ("publish", "unlist"):
        assert api.post(f"{BASE}/{aid}/{action}", headers=me.h).status_code == 409
    assert row(h, aid).status == state


def test_removed_artwork_is_read_only_for_the_artist(h, api, me):
    aid = mk_art(h, me.pid, images=2, status=ArtworkStatus.removed)
    first, second = image_ids(h, aid)
    assert api.get(f"{BASE}/{aid}", headers=me.h).status_code == 200
    responses = [
        patch(api, aid, me, description="x"),
        api.delete(f"{BASE}/{aid}", headers=me.h),
        api.post(f"{BASE}/{aid}/publish", headers=me.h),
        upload(api, aid, me),
        api.put(f"{BASE}/{aid}/images/order", json={"image_ids": [second, first]}, headers=me.h),
        api.post(f"{BASE}/{aid}/images/{second}/primary", headers=me.h),
        api.delete(f"{BASE}/{aid}/images/{second}", headers=me.h),
    ]
    for r in responses:
        assert (r.status_code, r.json()["detail"]) == (409, REMOVED), r.request.url
    assert image_ids(h, aid) == [first, second] and row(h, aid).deleted_at is None


# ---- delete ----

def test_delete_is_soft(h, api, me):
    aid = mk_art(h, me.pid, images=1, status=ArtworkStatus.published)
    assert api.delete(f"{BASE}/{aid}", headers=me.h).status_code == 204
    art = row(h, aid)
    assert art.deleted_at is not None and art.status == ArtworkStatus.removed
    assert api.get(f"{BASE}/{aid}", headers=me.h).status_code == 404
    assert api.delete(f"{BASE}/{aid}", headers=me.h).status_code == 404
    assert len(image_ids(h, aid)) == 1


@pytest.mark.parametrize("fields", [
    {"status": ArtworkStatus.reserved},
    {"status": ArtworkStatus.sold, "sold": True},
    {"status": ArtworkStatus.unlisted, "sold": True},
])
def test_delete_blocked_when_reserved_or_sold(h, api, me, fields):
    aid = mk_art(h, me.pid, **fields)
    assert api.delete(f"{BASE}/{aid}", headers=me.h).status_code == 409
    assert row(h, aid).deleted_at is None


# ---- images ----

def test_upload_several_files_and_manage(h, api, me, storage):
    aid = mk_art(h, me.pid)
    r = upload(api, aid, me, make_image_bytes(exif=True), make_image_bytes(), alt_text="A")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["failed"] == [] and len(body["uploaded"]) == 2 and len(storage.objects) == 4
    a, b = [i["id"] for i in body["uploaded"]]
    assert body["uploaded"][0]["is_primary"] and body["uploaded"][0]["alt_text"] == "A"
    assert all(ct == "image/webp" for _, ct in storage.objects.values())
    assert not any(b"SecretCameraMaker" in data for data, _ in storage.objects.values())

    base = f"{BASE}/{aid}/images"
    assert [i["id"] for i in api.get(base, headers=me.h).json()] == [a, b]
    r = api.put(f"{base}/order", json={"image_ids": [b, a]}, headers=me.h)
    assert (r.status_code, [i["id"] for i in r.json()]) == (200, [b, a])
    assert api.put(f"{base}/order", json={"image_ids": [a]}, headers=me.h).status_code == 422
    r = api.post(f"{base}/{b}/primary", headers=me.h)
    assert [i["id"] for i in r.json() if i["is_primary"]] == [b]
    assert api.delete(f"{base}/{a}", headers=me.h).status_code == 204
    assert api.delete(f"{base}/{a}", headers=me.h).json() == {"detail": "Image not found"}
    assert api.post(f"{BASE}/{aid}/publish", headers=me.h).status_code == 200
    assert api.delete(f"{base}/{b}", headers=me.h).status_code == 409  # rule 10


def test_one_bad_file_does_not_block_the_batch(h, api, me):
    aid = mk_art(h, me.pid)
    r = upload(api, aid, me, make_image_bytes(), b"<?php ?>", make_image_bytes())
    assert r.status_code == 201
    assert len(r.json()["uploaded"]) == 2
    assert r.json()["failed"] == [{
        "index": 1, "filename": "p1.jpg", "status": 422,
        "detail": "That file is not a valid JPEG, PNG or WebP image.",
    }]


def test_upload_errors_when_nothing_was_stored(h, api, me, monkeypatch):
    aid = mk_art(h, me.pid)
    r = upload(api, aid, me, b"junk")
    assert (r.status_code, r.json()) == (
        422, {"detail": "That file is not a valid JPEG, PNG or WebP image."})

    from app.services import image_processing
    monkeypatch.setattr(image_processing, "MAX_UPLOAD_BYTES", 100)
    assert upload(api, aid, me, make_image_bytes(size=(400, 400))).status_code == 413
    monkeypatch.undo()

    monkeypatch.setattr(image_processing, "MAX_PIXELS", 100)
    assert upload(api, aid, me).status_code == 413
    monkeypatch.undo()

    app.dependency_overrides[get_image_storage] = lambda: InMemoryStorage(fail_put_after=0)
    assert upload(api, aid, me).status_code == 502
    app.dependency_overrides[get_image_storage] = lambda: UnconfiguredStorage()
    r = upload(api, aid, me)
    assert (r.status_code, r.json()) == (503, {"detail": "Image storage is not configured."})
    assert image_ids(h, aid) == []


def test_upload_image_limit(h, api, me, monkeypatch, storage):
    monkeypatch.setattr(images_service, "MAX_IMAGES_PER_ARTWORK", 2)
    aid = mk_art(h, me.pid, images=1)
    r = upload(api, aid, me, make_image_bytes(), make_image_bytes())
    assert r.status_code == 201 and len(r.json()["uploaded"]) == 1
    assert r.json()["failed"][0]["status"] == 409
    r = upload(api, aid, me)
    assert (r.status_code, r.json()["detail"]) == (409, "An artwork can have at most 2 images.")
    assert len(image_ids(h, aid)) == 2 and len(storage.objects) == 2


def test_too_many_files_in_one_request(h, api, me, monkeypatch, storage):
    monkeypatch.setattr(images_service, "MAX_IMAGES_PER_ARTWORK", 2)
    aid = mk_art(h, me.pid)
    r = upload(api, aid, me, *[make_image_bytes()] * 3)
    assert (r.status_code, r.json()["detail"]) == (422, "Upload at most 2 images at a time.")
    assert not storage.objects


def test_image_limit_holds_under_concurrent_uploads(h, me, monkeypatch):
    """SQLite has no FOR UPDATE, so the row lock is emulated: a session that issues a locking
    SELECT holds a shared asyncio.Lock until it commits or rolls back. The limit only holds if
    the service locks BEFORE counting."""
    monkeypatch.setattr(images_service, "MAX_IMAGES_PER_ARTWORK", 3)
    aid = mk_art(h, me.pid)
    locked_sql: list[str] = []
    row_lock = asyncio.Lock()

    class LockingSession(AsyncSession):
        holds = False

        async def execute(self, statement, *args, **kwargs):
            if getattr(statement, "_for_update_arg", None) is not None and not self.holds:
                locked_sql.append(str(statement.compile(dialect=postgresql.dialect())))
                await row_lock.acquire()
                self.holds = True
            result = await super().execute(statement, *args, **kwargs)
            await asyncio.sleep(0)  # invite interleaving
            return result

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

    async def one():
        async with maker() as s:
            try:
                await images_service.add_image(
                    s, st, aid, make_image_bytes(), owner_id=me.pid)
                return "ok"
            except images_service.ImageLimitReachedError:
                return "limit"

    async def go():
        return await asyncio.gather(*[one() for _ in range(6)])

    results = h.run(go())
    assert sorted(results) == ["limit"] * 3 + ["ok"] * 3
    assert len(image_ids(h, aid)) == 3
    assert "FOR UPDATE" in locked_sql[0] and "artist_id" in locked_sql[0]
