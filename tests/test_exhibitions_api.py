import uuid
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_optional_user
from app.db.session import get_db
from app.main import app
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artist_profile import ArtistProfile
from app.models.artwork_image import ArtworkImage
from app.models.exhibition import Exhibition, ExhibitionArtwork
from app.models.user import User
from app.services.teaser import TEASER_LIMIT

LIST_KEYS = {"id", "title", "slug", "cover_image_url", "viewer_kind", "description", "locked"}


@pytest.fixture
def api(harness):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    client.h = harness
    client.artist = harness.make_artist()
    yield client
    app.dependency_overrides.clear()


def _add(h, *objs):
    async def go():
        async with h.session() as s:
            s.add_all(objs)
            await s.commit()

    h.run(go())


def exhibition(api, slug="show", published=True, kind="vendor_embed", sort_order=0, **kw):
    ex = Exhibition(
        id=uuid.uuid4(), title=kw.pop("title", slug.title()), slug=slug, viewer_kind=kind,
        vr_tour_url="https://x.example/tour" if kind == "vendor_embed" else None,
        is_published=published, sort_order=sort_order, **kw,
    )
    _add(api.h, ex)
    return ex.id


def artwork(api, ex_id=None, wall=None, status=ArtworkStatus.published, slug=None, **kw):
    kw.setdefault("listing_type", ListingType.display)
    a = Artwork(
        id=uuid.uuid4(), artist_id=api.artist, title=kw.pop("title", "Work"),
        slug=slug or f"w-{uuid.uuid4().hex[:8]}", status=status, **kw,
    )
    _add(api.h, a)
    if ex_id is not None:
        _add(api.h, ExhibitionArtwork(exhibition_id=ex_id, artwork_id=a.id, wall_position=wall))
    return a.id


def test_list_only_published_ordered_by_sort_order(api):
    exhibition(api, "b", sort_order=2)
    exhibition(api, "a", sort_order=1)
    exhibition(api, "hidden", published=False)
    r = api.get("/api/v1/exhibitions")
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["slug"] for i in items] == ["a", "b"]
    assert set(items[0]) == LIST_KEYS


@pytest.mark.parametrize("slug", ["nope", "draft"])
def test_unknown_and_unpublished_slug_404(api, slug):
    exhibition(api, "draft", published=False)
    r = api.get(f"/api/v1/exhibitions/{slug}")
    assert r.status_code == 404
    assert r.json() == {"detail": "Exhibition not found"}


def test_vendor_detail_has_url_and_no_artworks(api):
    exhibition(api, "v", kind="vendor_embed", description="d")
    body = api.get("/api/v1/exhibitions/v").json()
    assert body["vr_tour_url"] == "https://x.example/tour"
    assert "artworks" not in body
    assert body["description"] == "d"
    assert "starts_on" in body and "ends_on" in body


def test_first_party_detail_has_artworks_and_no_url(api):
    ex = exhibition(api, "f", kind="first_party")
    artwork(api, ex, wall=1)
    body = api.get("/api/v1/exhibitions/f").json()
    assert "vr_tour_url" not in body
    assert len(body["artworks"]) == 1
    art = body["artworks"][0]
    for k in ("wall_position", "width_cm", "height_cm", "texture_url", "image_width_px",
              "image_height_px", "primary_image_url", "artist"):
        assert k in art


def test_artworks_ordered_by_wall_position_nulls_last(api):
    ex = exhibition(api, "f", kind="first_party")
    artwork(api, ex, wall=None, title="none")
    artwork(api, ex, wall=2, title="two")
    artwork(api, ex, wall=1, title="one")
    titles = [a["title"] for a in api.get("/api/v1/exhibitions/f").json()["artworks"]]
    assert titles == ["one", "two", "none"]


def test_non_public_artworks_excluded(api):
    ex = exhibition(api, "f", kind="first_party")
    artwork(api, ex, 1, title="ok")
    artwork(api, ex, 2, status=ArtworkStatus.draft, title="draft")
    artwork(api, ex, 3, status=ArtworkStatus.removed, title="removed")
    titles = [a["title"] for a in api.get("/api/v1/exhibitions/f").json()["artworks"]]
    assert titles == ["ok"]


def test_price_is_string_and_sold_status_present(api):
    ex = exhibition(api, "f", kind="first_party")
    artwork(api, ex, 1, listing_type=ListingType.sale, price=Decimal("1200.00"),
            status=ArtworkStatus.sold, sold=True, sold_price=Decimal("1100.00"))
    art = api.get("/api/v1/exhibitions/f").json()["artworks"][0]
    assert art["price"] == "1200.00"
    assert art["sold_price"] == "1100.00"
    assert art["status"] == "sold"
    assert art["sold"] is True


def test_texture_url_prefers_preview(api):
    ex = exhibition(api, "f", kind="first_party")
    a1 = artwork(api, ex, 1, primary_image_url="https://c/legacy1.jpg")
    a2 = artwork(api, ex, 2, primary_image_url="https://c/legacy2.jpg")
    a3 = artwork(api, ex, 3, primary_image_url="https://c/legacy3.jpg")
    _add(api.h,
         ArtworkImage(artwork_id=a1, url="https://c/full1.jpg", preview_url="https://c/prev1.jpg",
                      is_primary=True, width_px=800, height_px=600),
         ArtworkImage(artwork_id=a2, url="https://c/full2.jpg", is_primary=True))
    arts = {a["id"]: a for a in api.get("/api/v1/exhibitions/f").json()["artworks"]}
    assert arts[str(a1)]["texture_url"] == "https://c/prev1.jpg"
    assert arts[str(a1)]["image_width_px"] == 800
    assert arts[str(a1)]["image_height_px"] == 600
    assert arts[str(a2)]["texture_url"] == "https://c/full2.jpg"
    assert arts[str(a3)]["texture_url"] == "https://c/legacy3.jpg"
    assert arts[str(a3)]["image_width_px"] is None


def test_list_ties_on_sort_order_break_by_created_at_then_id(api):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    # slugs/ids chosen so neither slug order nor creation order matches by accident
    exhibition(api, "late", sort_order=1, created_at=base + timedelta(days=2))
    exhibition(api, "early", sort_order=1, created_at=base)
    exhibition(api, "mid", sort_order=1, created_at=base + timedelta(days=1))
    exhibition(api, "first", sort_order=0, created_at=base + timedelta(days=9))
    items = api.get("/api/v1/exhibitions").json()["items"]
    assert [i["slug"] for i in items] == ["first", "early", "mid", "late"]


# ---- guests get the first gallery only (issue #96) ----

def sign_in():
    app.dependency_overrides[get_optional_user] = lambda: SimpleNamespace(id=uuid.uuid4())


def locks(api):
    return {i["slug"]: i["locked"] for i in api.get("/api/v1/exhibitions").json()["items"]}


def test_list_locks_all_but_the_first_published_gallery_for_guests(api):
    exhibition(api, "draft", published=False, sort_order=0)  # drafts never count as first
    exhibition(api, "second", sort_order=2, kind="first_party")
    exhibition(api, "one", sort_order=1, description="About one")
    exhibition(api, "third", sort_order=3, description="About three", cover_image_url="https://c/3.jpg")
    items = api.get("/api/v1/exhibitions").json()["items"]
    assert [(i["slug"], i["locked"]) for i in items] == [
        ("one", False), ("second", True), ("third", True)]
    for item in items:
        assert set(item) == LIST_KEYS  # never a vr_tour_url or artworks in the list
    assert items[2]["title"] == "Third"
    assert items[2]["description"] == "About three"
    assert items[2]["cover_image_url"] == "https://c/3.jpg"


def test_list_nothing_is_locked_when_signed_in(api):
    exhibition(api, "a", sort_order=1)
    exhibition(api, "b", sort_order=2)
    sign_in()
    assert locks(api) == {"a": False, "b": False}


def test_first_gallery_follows_reordering_and_publishing(api):
    a = exhibition(api, "a", sort_order=1)
    exhibition(api, "b", sort_order=2)
    assert locks(api) == {"a": False, "b": True}

    async def update(**values):
        async with api.h.session() as s:
            ex = await s.get(Exhibition, a)
            for key, value in values.items():
                setattr(ex, key, value)
            await s.commit()

    api.h.run(update(sort_order=3))
    assert locks(api) == {"b": False, "a": True}
    assert api.get("/api/v1/exhibitions/a").json()["locked"] is True
    assert api.get("/api/v1/exhibitions/b").json()["locked"] is False

    api.h.run(update(sort_order=1, is_published=False))
    assert locks(api) == {"b": False}


def test_first_gallery_tie_on_sort_order_is_the_oldest(api):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    exhibition(api, "newer", created_at=base + timedelta(days=1))
    exhibition(api, "older", created_at=base)
    assert locks(api) == {"older": False, "newer": True}
    assert api.get("/api/v1/exhibitions/newer").json()["locked"] is True


@pytest.mark.parametrize("kind", ["vendor_embed", "first_party"])
def test_guest_on_a_locked_gallery_gets_no_tour_and_no_artworks(api, kind):
    exhibition(api, "open", sort_order=1)
    ex = exhibition(api, "shut", sort_order=2, kind=kind, description="d",
                    cover_image_url="https://c/s.jpg")
    artwork(api, ex, 1)
    r = api.get("/api/v1/exhibitions/shut")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == LIST_KEYS | {"starts_on", "ends_on", "teaser"}
    assert body["locked"] is True and body["teaser"] is False
    assert body["description"] == "d"
    assert body["cover_image_url"] == "https://c/s.jpg"

    sign_in()
    full = api.get("/api/v1/exhibitions/shut").json()
    assert full["locked"] is False and full["teaser"] is False
    assert ("vr_tour_url" if kind == "vendor_embed" else "artworks") in full


def test_guest_on_the_first_vendor_gallery_gets_the_tour(api):
    exhibition(api, "v")
    body = api.get("/api/v1/exhibitions/v").json()
    assert body["locked"] is False and body["teaser"] is False
    assert body["vr_tour_url"] == "https://x.example/tour"


def test_guest_sees_everything_in_the_first_first_party_gallery(api):
    ex = exhibition(api, "f", kind="first_party")
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ids = [str(artwork(api, ex, i, published_at=base + timedelta(days=i), slug=f"w{i}"))
           for i in range(TEASER_LIMIT + 4)]
    body = api.get("/api/v1/exhibitions/f").json()
    assert body["locked"] is False and body["teaser"] is False
    assert [a["id"] for a in body["artworks"]] == ids
    # The catalogue teaser is untouched: the oldest work's own page still needs a login.
    assert api.get("/api/v1/artworks/w0").status_code == 401


def test_first_gallery_still_hides_deactivated_and_non_public_artists_from_guests(api):
    ex = exhibition(api, "f", kind="first_party")
    shown = str(artwork(api, ex, 1))
    gone = api.h.make_artist("Gone Artist")
    unpublished = api.h.make_artist("New Artist")
    for wall, artist, status in ((2, gone, ArtworkStatus.published),
                                 (3, unpublished, ArtworkStatus.draft)):
        api.artist, mine = artist, api.artist
        artwork(api, ex, wall, status=status)
        api.artist = mine

    async def deactivate():
        async with api.h.session() as s:
            profile = await s.get(ArtistProfile, gone)
            (await s.get(User, profile.user_id)).is_active = False
            await s.commit()

    api.h.run(deactivate())
    assert [a["id"] for a in api.get("/api/v1/exhibitions/f").json()["artworks"]] == [shown]


def test_gallery_responses_vary_on_authorization(api):
    exhibition(api, "a", sort_order=1)
    exhibition(api, "b", sort_order=2)
    for path in ("/api/v1/exhibitions", "/api/v1/exhibitions/a", "/api/v1/exhibitions/b"):
        anon = api.get(path)
        assert anon.headers["vary"].startswith("Authorization")
        assert "cache-control" not in anon.headers
        sign_in()
        signed = api.get(path, headers={"Authorization": "Bearer x"})
        assert signed.headers["cache-control"] == "private, no-store"
        app.dependency_overrides.pop(get_optional_user)


def test_bad_token_on_the_list_is_401_not_a_locked_view(api):
    exhibition(api, "a")
    r = api.get("/api/v1/exhibitions", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert r.json() == {"detail": "Not authenticated"}
