"""`primary_preview_url` (issue #28): the primary image's 800px preview on every artwork card.
SQLite stands in for Postgres (no Postgres is reachable in dev)."""
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from sqlalchemy import event

from app.api.deps import get_current_admin_user
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.exhibition import Exhibition, ExhibitionArtwork
from app.main import app
# fixtures (h, storage, api) and user helpers; importing also registers the SQLite type shims
from tests.test_artist_identity import api, auth, h, mk_artist, storage  # noqa: F401

V1 = "/api/v1"


@pytest.fixture
def me(h):
    uid, pid = mk_artist(h)

    async def approve():
        async with h.session() as s:
            profile = await s.get(ArtistProfile, pid)
            profile.approved_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
            s.add(Exhibition(id=uuid.uuid4(), title="Room", slug="room",
                             viewer_kind="first_party", is_published=True))
            await s.commit()

    h.run(approve())
    return type("Me", (), {"pid": pid, "h": auth(uid)})


def mk_work(h, pid, kind, n=0, status=ArtworkStatus.published):
    """kind: "stored" (primary has a preview), "external" (primary has none, though another
    image does), "bare" (legacy URL with no image row). Returns (id, slug, expected preview)."""
    aid = uuid.uuid4()
    slug = f"{kind}-{n}-{aid.hex[:6]}"
    full = f"https://cdn.test/{slug}.webp"
    preview = f"https://cdn.test/{slug}-800.webp"

    async def go():
        async with h.session() as s:
            s.add(Artwork(id=aid, artist_id=pid, title=slug, slug=slug, year=2024, medium="Oil",
                          listing_type=ListingType.display, status=status,
                          primary_image_url=full))
            await s.flush()
            if kind == "stored":
                s.add(ArtworkImage(artwork_id=aid, url=full, preview_url=preview,
                                   sort_order=1, is_primary=True))
                s.add(ArtworkImage(artwork_id=aid, url=full + "?2", sort_order=0,
                                   preview_url="https://cdn.test/other-800.webp"))
            elif kind == "external":
                s.add(ArtworkImage(artwork_id=aid, url=full, sort_order=0, is_primary=True))
                s.add(ArtworkImage(artwork_id=aid, url=full + "?2", sort_order=1,
                                   preview_url="https://cdn.test/other-800.webp"))
            room = (await s.execute(Exhibition.__table__.select())).first()
            s.add(ExhibitionArtwork(exhibition_id=room.id, artwork_id=aid))
            await s.commit()

    h.run(go())
    return str(aid), slug, preview if kind == "stored" else None


@pytest.fixture
def works(h, me):
    return [mk_work(h, me.pid, kind) for kind in ("stored", "external", "bare")]


def expected(works):
    return {aid: preview for aid, _slug, preview in works}


def previews(cards):
    for card in cards:
        assert card["primary_image_url"].endswith(".webp")  # full URL is still served
    return {card["id"]: card["primary_preview_url"] for card in cards}


def get(api, path, **kw):
    response = api.get(V1 + path, **kw)
    assert response.status_code == 200, response.text
    return response.json()


def test_catalogue_list_logged_in_and_anonymous(api, me, works):
    assert previews(get(api, "/artworks", headers=me.h)["items"]) == expected(works)
    assert previews(get(api, "/artworks")["items"]) == expected(works)


def test_featured(api, works):
    assert previews(get(api, "/artworks/featured")["display"]) == expected(works)


def test_artwork_detail(api, me, works):
    for aid, slug, preview in works:
        body = get(api, f"/artworks/{slug}", headers=me.h)
        assert body["primary_preview_url"] == preview


def test_artist_detail_works(api, me, works):
    assert previews(get(api, "/artists/artist-one", headers=me.h)["works"]) == expected(works)


def test_exhibition_artworks(api, me, works):
    assert previews(get(api, "/exhibitions/room", headers=me.h)["artworks"]) == expected(works)


def test_studio_list_overview_and_detail(api, me, works):
    assert previews(get(api, "/studio/artworks", headers=me.h)["items"]) == expected(works)
    assert previews(get(api, "/studio/overview", headers=me.h)["recent"]) == expected(works)
    for aid, _slug, preview in works:
        assert get(api, f"/studio/artworks/{aid}", headers=me.h)["primary_preview_url"] == preview


def test_studio_writes_return_it(api, h, me):
    aid, _slug, preview = mk_work(h, me.pid, "stored", status=ArtworkStatus.draft)
    base = f"{V1}/studio/artworks/{aid}"
    live, _slug, live_preview = mk_work(h, me.pid, "stored", 1)  # published, so approved
    approved = f"{V1}/studio/artworks/{live}"
    for response, expect in (
        (api.patch(base, json={"description": "d"}, headers=me.h), preview),
        (api.post(f"{base}/submit", headers=me.h), preview),
        (api.post(f"{base}/withdraw", headers=me.h), preview),
        (api.post(f"{approved}/unlist", headers=me.h), live_preview),
        (api.post(f"{approved}/publish", headers=me.h), live_preview),
    ):
        assert response.status_code == 200, response.text
        assert response.json()["primary_preview_url"] == expect
    created = api.post(f"{V1}/studio/artworks", json={"title": "New"}, headers=me.h)
    assert created.status_code == 201
    assert created.json()["primary_preview_url"] is None


def test_admin_json_list_and_patch(api, works):
    app.dependency_overrides[get_current_admin_user] = lambda: object()
    assert previews(get(api, "/admin/artworks")) == expected(works)
    aid, _slug, preview = works[0]
    response = api.patch(f"{V1}/admin/artworks/{aid}", json={"status": "unlisted"})
    assert response.status_code == 200, response.text
    assert response.json()["primary_preview_url"] == preview


@contextmanager
def count_queries(h):
    statements = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(h.engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(h.engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.parametrize("path", [
    "/artworks", "/artworks/featured", "/artists/artist-one", "/exhibitions/room",
    "/studio/artworks", "/studio/overview", "/admin/artworks",
])
def test_query_count_does_not_grow_with_the_number_of_cards(api, h, me, path):
    app.dependency_overrides[get_current_admin_user] = lambda: object()
    mk_work(h, me.pid, "stored")
    with count_queries(h) as one:
        get(api, path, headers=me.h)
    for n in range(1, 4):
        mk_work(h, me.pid, "stored", n)
    with count_queries(h) as four:
        get(api, path, headers=me.h)
    assert len(four) == len(one)
