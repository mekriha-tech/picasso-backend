"""Issue #114: admin-controlled display order (pin to top / push to end)."""
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin_panel.auth import get_session_admin_user
from app.db.session import get_db
from app.main import app
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.services import catalogue
from app.services.catalogue import InvalidCursorError

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Shelf:
    def __init__(self, harness):
        self.h = harness
        self.artist = harness.make_artist("Elena Frost")
        self.n = 0

    def add(self, name, priority=0, age_days=0, listing=ListingType.display, price=None,
            status=ArtworkStatus.published):
        """age_days: how long ago it was published (bigger = older)."""
        self.n += 1

        async def go():
            async with self.h.session() as s:
                a = Artwork(
                    artist_id=self.artist, title=name, slug=f"{name.lower()}-{self.n}", year=2020,
                    medium="Oil", status=status, listing_type=listing, price=price,
                    published_at=T0 - timedelta(days=age_days), display_priority=priority,
                )
                s.add(a)
                await s.commit()
                return a.id

        return self.h.run(go())

    def list(self, **kw):
        async def go():
            async with self.h.session() as s:
                return await catalogue.list_public_artworks(s, **kw)

        items, cursor = self.h.run(go())
        return [i["title"] for i in items], cursor

    def all_pages(self, limit, **kw):
        titles, cursor, pages = [], None, 0
        while True:
            page, cursor = self.list(limit=limit, cursor=cursor, **kw)
            titles += page
            pages += 1
            if cursor is None:
                return titles, pages

    def run(self, fn):
        async def go():
            async with self.h.session() as s:
                return await fn(s)

        return self.h.run(go())


@pytest.fixture
def shelf(harness):
    return Shelf(harness)


def test_priority_beats_recency(shelf):
    shelf.add("New", age_days=1)
    shelf.add("Pinned", priority=5, age_days=90)
    assert shelf.list()[0] == ["Pinned", "New"]


def test_higher_priority_first_and_negative_last(shelf):
    shelf.add("Last", priority=-3, age_days=0)
    shelf.add("Normal", age_days=5)
    shelf.add("Two", priority=2, age_days=50)
    shelf.add("Ten", priority=10, age_days=80)
    assert shelf.list()[0] == ["Ten", "Two", "Normal", "Last"]


def test_equal_priority_falls_back_to_newest(shelf):
    shelf.add("Old", priority=4, age_days=30)
    shelf.add("Newer", priority=4, age_days=2)
    shelf.add("Mid", priority=4, age_days=10)
    assert shelf.list()[0] == ["Newer", "Mid", "Old"]


def test_price_sort_ignores_priority(shelf):
    shelf.add("Cheap", priority=-50, listing=ListingType.sale, price=Decimal("100.00"))
    shelf.add("Dear", priority=50, listing=ListingType.sale, price=Decimal("900.00"))
    assert shelf.list(sort="price_asc")[0] == ["Cheap", "Dear"]
    assert shelf.list(sort="price_desc")[0] == ["Dear", "Cheap"]
    assert shelf.all_pages(1, sort="price_asc")[0] == ["Cheap", "Dear"]


def test_cursor_across_page_boundaries_with_mixed_priorities(shelf):
    expected = []
    for i in range(3):
        shelf.add(f"P5-{i}", priority=5, age_days=i)
    for i in range(4):
        shelf.add(f"P0-{i}", priority=0, age_days=i)
    for i in range(3):
        shelf.add(f"M1-{i}", priority=-1, age_days=i)
    # a pinned-but-old work and a recent unpinned one straddle the group boundary
    shelf.add("P5-old", priority=5, age_days=400)
    expected = (
        ["P5-0", "P5-1", "P5-2", "P5-old"]
        + [f"P0-{i}" for i in range(4)]
        + [f"M1-{i}" for i in range(3)]
    )
    for limit in (1, 2, 3, 4, 5, 7):
        titles, pages = shelf.all_pages(limit)
        assert titles == expected, limit
        assert len(set(titles)) == len(titles)
        assert pages == -(-len(expected) // limit) or pages == len(expected) // limit + 1


def test_legacy_cursor_without_priority_still_works(shelf):
    from app.services.pagination import encode_cursor

    a = shelf.add("A", age_days=1)
    shelf.add("B", age_days=2)
    legacy = encode_cursor(T0 - timedelta(days=1), a)
    assert shelf.list(cursor=legacy)[0] == ["B"]


def test_garbage_priority_in_cursor_is_invalid(shelf):
    from app.services.pagination import encode_cursor

    bad = encode_cursor("abc|2026-01-01T00:00:00+00:00", uuid.uuid4())
    with pytest.raises(InvalidCursorError):
        shelf.list(cursor=bad)


def test_featured_rows_and_artist_works_use_priority(shelf):
    for i in range(4):
        shelf.add(f"S{i}", age_days=i)
    shelf.add("Pinned", priority=1, age_days=300)
    shelf.add("Buried", priority=-1, age_days=0)

    async def featured(s):
        return await catalogue.get_featured_artworks(s)

    rows = shelf.run(featured)["display"]
    assert [c["title"] for c in rows] == ["Pinned", "S0", "S1"]

    async def artist(s):
        return await catalogue.get_artist_by_slug(s, "elena-frost")

    works = shelf.run(artist)["works"]
    assert [w["title"] for w in works] == ["Pinned", "S0", "S1", "S2", "S3", "Buried"]


def test_teaser_and_featured_agree(shelf):
    ids = {}
    for i in range(14):
        ids[f"S{i}"] = shelf.add(f"S{i}", age_days=i)
    pinned = shelf.add("Pinned", priority=1, age_days=900)
    shelf.add("Buried", priority=-1, age_days=0)

    teaser = shelf.run(catalogue.get_teaser_artwork_ids)
    assert pinned in teaser
    assert ids["S0"] in teaser and ids["S10"] in teaser
    assert ids["S13"] not in teaser  # 12 teaser works; the pinned one displaced the 13th

    featured = shelf.run(lambda s: catalogue.get_featured_artworks(s))
    featured_titles = {c["title"] for rows in featured.values() for c in rows}
    by_id = {v: k for k, v in ids.items()}
    assert {by_id.get(i, "Pinned") for i in teaser} >= featured_titles


# ---- schema ----


def test_check_constraint_range(shelf):
    from sqlalchemy.exc import IntegrityError

    for bad in (101, -101):
        with pytest.raises(IntegrityError):
            shelf.add("Bad", priority=bad)
    shelf.add("Edge-hi", priority=100)
    shelf.add("Edge-lo", priority=-100)


def test_migration_adds_column_after_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[1]
    script = ScriptDirectory.from_config(Config(str(root / "alembic.ini")))
    assert len(script.get_heads()) == 1
    text = (root / "migrations" / "versions" / "d1a4c7e9b2f6_artwork_display_priority.py").read_text()
    assert "display_priority" in text and "BETWEEN -100 AND 100" in text


# ---- admin form ----


class Panel:
    def __init__(self, client, harness):
        self.c, self.h = client, harness
        self.artist_id = harness.make_artist("Elena Frost")

    def token(self):
        html = self.c.get("/admin/artworks/new").text
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    def post(self, path, data):
        return self.c.post(path, data={**data, "csrf_token": self.token()}, follow_redirects=False)

    def form(self, **over):
        values = {
            "artist_id": str(self.artist_id), "title": "Sunset", "year": "2021", "medium": "Oil",
            "listing_type": "display", "price": "",
        }
        values.update(over)
        return values

    def artwork(self, aid):
        async def go():
            async with self.h.session() as s:
                return (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()

        return self.h.run(go())

    def create(self, **over):
        r = self.post("/admin/artworks/new", self.form(**over))
        assert r.status_code == 303, r.text
        return uuid.UUID(re.search(r"/artworks/([0-9a-f-]{36})/edit", r.headers["location"]).group(1))


@pytest.fixture
def panel(harness):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_session_admin_user] = lambda: object()
    yield Panel(TestClient(app), harness)
    app.dependency_overrides.clear()


def test_form_shows_field_and_hint(panel):
    html = panel.c.get("/admin/artworks/new").text
    assert 'name="display_priority"' in html
    assert "Higher = earlier. Negative = last. 0 = normal." in html


def test_create_and_edit_priority(panel):
    aid = panel.create(display_priority="7")
    assert panel.artwork(aid).display_priority == 7
    r = panel.post(f"/admin/artworks/{aid}/edit", panel.form(display_priority="-4"))
    assert r.status_code == 303 and panel.artwork(aid).display_priority == -4
    assert 'name="display_priority" value="-4"' in panel.c.get(f"/admin/artworks/{aid}/edit").text
    panel.post(f"/admin/artworks/{aid}/edit", panel.form(display_priority=""))
    assert panel.artwork(aid).display_priority == 0  # blank means normal


def test_form_without_the_field_keeps_priority(panel):
    # other callers of the shared form validation (CSV import, review grid) never send it
    aid = panel.create(display_priority="9")
    from app.services import artwork_admin

    async def go():
        async with panel.h.session() as s:
            art = (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()
            await artwork_admin.update_artwork(s, art, artwork_admin.form_values(art) | {"title": "Renamed"})

    panel.h.run(go())
    assert panel.artwork(aid).display_priority == 9


@pytest.mark.parametrize("bad", ["abc", "1.5", "101", "-101", "1e2", "99999999999"])
def test_invalid_priority_rejected(panel, bad):
    r = panel.post("/admin/artworks/new", panel.form(display_priority=bad))
    assert r.status_code == 422
    assert "Display priority must be a whole number from -100 to 100." in r.text


def test_priority_boundaries_accepted(panel):
    for v in ("100", "-100", "0"):
        assert panel.artwork(panel.create(display_priority=v)).display_priority == int(v)


def test_admin_list_shows_priority_and_filters_pinned(panel):
    plain = panel.create(title="Plain")
    pinned = panel.create(title="Pinned", display_priority="3")
    last = panel.create(title="Buried", display_priority="-2")
    page = panel.c.get("/admin/artworks").text
    assert "Display priority" in page and all(t in page for t in ("Plain", "Pinned", "Buried"))
    only = panel.c.get("/admin/artworks?pinned=1").text
    assert "Pinned" in only and "Buried" in only and "Plain" not in only
    ordered = panel.c.get("/admin/artworks?sort=priority").text
    assert ordered.index("Pinned") < ordered.index("Plain") < ordered.index("Buried")
    assert pinned and plain and last


def test_admin_routes_need_admin_session(harness):
    app.dependency_overrides.clear()
    c = TestClient(app)
    assert c.get("/admin/artworks?pinned=1", follow_redirects=False).status_code in (302, 303, 401, 403)
    assert c.post("/admin/artworks/new", data={}, follow_redirects=False).status_code in (302, 303, 401, 403)
