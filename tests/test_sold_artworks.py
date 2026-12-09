"""Marking an artwork sold applies PRD rule 20, and undoing it restores the listing (issue #63)."""
import html
import importlib.util
import io
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.admin_panel.auth import get_session_admin_user
from app.api.deps import get_current_admin_user, get_optional_user
from app.db.session import get_db
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services.badges import compute_badge
from app.services.storage import get_image_storage
from tests.fakes import InMemoryStorage

ROOT = Path(__file__).resolve().parents[1]
REVISION = "b4e8f1a6c2d7"
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)
API = "/api/v1"
LOCKED = "Sold artworks can't change listing type or price."


class Shop:
    def __init__(self, client, harness):
        self.c, self.h = client, harness
        self.artist = harness.make_artist("Elena Frost")

    def add(self, *objs):
        async def go():
            async with self.h.session() as s:
                s.add_all(objs)
                await s.commit()

        self.h.run(go())

    def work(self, status=ArtworkStatus.published, price="45000.00", **kw):
        kw.setdefault("listing_type", ListingType.sale if price else ListingType.display)
        aid = uuid.uuid4()
        self.add(Artwork(
            id=aid, artist_id=self.artist, title="Niyantran", slug=f"w-{aid.hex[:8]}", year=2024,
            medium="Oil", status=status, price=Decimal(price) if price else None, **kw,
        ))
        self.add(ArtworkImage(artwork_id=aid, url="https://x.example/a.jpg", is_primary=True))
        return aid

    def row(self, aid) -> Artwork:
        async def go():
            async with self.h.session() as s:
                return (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()

        return self.h.run(go())

    def audit(self, aid) -> list[str]:
        async def go():
            async with self.h.session() as s:
                query = select(AdminAuditLog.action).where(AdminAuditLog.artwork_id == aid)
                return list((await s.execute(query)).scalars().all())

        return self.h.run(go())

    def token(self):
        page = self.c.get("/admin/artworks/new").text
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def post(self, path, **data):
        data["csrf_token"] = self.token()
        return self.c.post(path, data=data, follow_redirects=False)

    def panel_status(self, aid, status, **data):
        r = self.post(f"/admin/artworks/{aid}/status?next=edit", new_status=status, **data)
        assert r.status_code == 303, r.text
        return r.headers["location"]

    def json_status(self, aid, status):
        r = self.c.patch(f"{API}/admin/artworks/{aid}", json={"status": status})
        assert r.status_code == 200, r.text
        return r.json()

    def public(self, aid) -> dict:
        r = self.c.get(f"{API}/artworks/{self.row(aid).slug}")
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
def shop(harness):
    admin = User(id=uuid.uuid4(), email="admin@picasso.test", full_name="Admin", is_admin=True)

    async def go():
        async with harness.session() as s:
            s.add(admin)
            await s.commit()

    harness.run(go())

    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_admin_user] = lambda: admin
    app.dependency_overrides[get_session_admin_user] = lambda: admin
    app.dependency_overrides[get_optional_user] = lambda: admin  # no logged-out teaser
    app.dependency_overrides[get_image_storage] = lambda: InMemoryStorage()
    yield Shop(TestClient(app), harness)
    app.dependency_overrides.clear()


def money(value):
    return None if value is None else Decimal(value)


def listing(a: Artwork):
    return a.listing_type.value, money(a.price)


def sale(a: Artwork):
    return a.sold, money(a.sold_price), a.sold_at is not None


FOR_SALE = ("sale", Decimal("45000.00"))
DISPLAY = ("display", None)
NOT_SOLD = (False, None, False)


# ---- marking sold ----

@pytest.mark.parametrize("path", ["json", "panel"])
def test_marking_sold_stops_the_work_being_offered(shop, path):
    aid = shop.work()
    (shop.json_status if path == "json" else shop.panel_status)(aid, "sold")
    body = shop.public(aid)
    assert {k: body[k] for k in ("status", "sold", "sold_price", "listing_type", "price", "badge")} == {
        "status": "sold", "sold": True, "sold_price": "45000.00", "listing_type": "display",
        "price": None, "badge": "Sold",
    }
    assert sale(shop.row(aid)) == (True, Decimal("45000.00"), True)


def test_admin_can_enter_the_actual_sale_price(shop):
    aid = shop.work()
    shop.panel_status(aid, "sold", sold_price="40000.50")
    assert sale(shop.row(aid))[1] == Decimal("40000.50")
    assert shop.public(aid)["sold_price"] == "40000.50"
    shop.panel_status(aid, "published")
    assert listing(shop.row(aid)) == FOR_SALE  # the listed price, not the sale price


@pytest.mark.parametrize("bad", ["abc", "-5", "0", "1.005", "NaN", "10000000000"])
def test_invalid_sale_price_changes_nothing(shop, bad):
    aid = shop.work()
    assert "error=Sale%20price" in shop.panel_status(aid, "sold", sold_price=bad)
    a = shop.row(aid)
    assert (a.status, listing(a), sale(a)) == (ArtworkStatus.published, FOR_SALE, NOT_SOLD)


def test_amount_paid_with_other_statuses_is_rejected(shop):
    aid = shop.work()
    location = shop.panel_status(aid, "unlisted", sold_price="abc")
    assert "error=The%20amount%20paid%20applies%20to%20sold%20works%20only" in location
    a = shop.row(aid)
    assert (a.status, sale(a)) == (ArtworkStatus.published, NOT_SOLD)


def test_marking_sold_again_keeps_the_sale(shop):
    aid = shop.work()
    shop.panel_status(aid, "sold", sold_price="40000")
    first = shop.row(aid).sold_at
    shop.panel_status(aid, "sold")
    shop.json_status(aid, "sold")
    a = shop.row(aid)
    assert (money(a.sold_price), a.sold_at) == (Decimal("40000.00"), first)
    # A typed price corrects the amount; the date of the sale stays.
    shop.panel_status(aid, "sold", sold_price="41000")
    a = shop.row(aid)
    assert (money(a.sold_price), a.sold_at) == (Decimal("41000.00"), first)
    shop.panel_status(aid, "published")
    assert listing(shop.row(aid)) == FOR_SALE


def test_display_piece_without_a_price_can_be_sold_and_unsold(shop):
    aid = shop.work(price=None)
    shop.json_status(aid, "sold")
    a = shop.row(aid)
    assert (sale(a), listing(a)) == ((True, None, True), DISPLAY)
    assert shop.public(aid)["badge"] == "Sold"
    shop.json_status(aid, "published")
    a = shop.row(aid)
    assert (sale(a), listing(a)) == (NOT_SOLD, DISPLAY)


# ---- undoing a sale ----

@pytest.mark.parametrize("status", ["published", "reserved", "unlisted", "draft"])
def test_moving_out_of_sold_restores_the_listing(shop, status):
    aid = shop.work()
    shop.json_status(aid, "sold")
    shop.json_status(aid, status)
    a = shop.row(aid)
    assert (a.status.value, listing(a), sale(a)) == (status, FOR_SALE, NOT_SOLD)
    assert (a.listing_type_before_sale, a.price_before_sale) == (None, None)


def test_sold_row_without_a_recorded_listing_stays_on_display(shop):
    aid = shop.work(status=ArtworkStatus.sold, price=None)  # nothing recorded before the sale
    shop.json_status(aid, "published")
    a = shop.row(aid)
    assert (a.status, listing(a), sale(a)) == (ArtworkStatus.published, DISPLAY, NOT_SOLD)


def test_hidden_row_carrying_a_sale_is_not_unsold_by_publishing(shop):
    aid = shop.work(status=ArtworkStatus.unlisted, price=None, sold=True, sold_price=Decimal("9"))
    shop.json_status(aid, "published")
    assert sale(shop.row(aid))[:2] == (True, Decimal("9.00"))
    assert shop.public(aid)["badge"] == "Sold"


def test_sale_and_undo_are_audit_logged(shop):
    aid = shop.work()
    shop.panel_status(aid, "sold")
    shop.panel_status(aid, "sold")  # no change, no row
    assert shop.audit(aid) == ["artwork_marked_sold"]
    shop.panel_status(aid, "sold", sold_price="1")
    shop.json_status(aid, "published")
    assert sorted(shop.audit(aid)) == [
        "artwork_marked_sold", "artwork_sale_price_changed", "artwork_sale_undone",
    ]


# ---- nothing else can put a sold work back on sale ----

def edit_form(shop, **over):
    return {
        "artist_id": str(shop.artist), "title": "Niyantran", "year": "2024", "medium": "Oil",
        "listing_type": "display", "price": "", **over,
    }


def test_edit_form_cannot_reoffer_a_sold_work(shop):
    aid = shop.work()
    shop.panel_status(aid, "sold")
    r = shop.post(f"/admin/artworks/{aid}/edit", **edit_form(shop, listing_type="sale", price="5"))
    assert r.status_code == 422 and LOCKED in html.unescape(r.text)
    assert shop.post(f"/admin/artworks/{aid}/edit", **edit_form(shop, title="New")).status_code == 303
    a = shop.row(aid)
    assert (listing(a), sale(a)[0]) == (DISPLAY, True)


def test_admin_pages_show_the_sale(shop):
    aid = shop.work()
    assert 'name="sold_price"' in shop.c.get("/admin/artworks").text
    shop.panel_status(aid, "sold", sold_price="40000")
    page = shop.c.get(f"/admin/artworks/{aid}/edit").text
    assert '<span class="badge">Sold</span>' in page and "40000.00" in page
    assert 'value="sale"' not in page  # only "display" is offered for a sold work
    assert '<span class="badge">Sold</span>' in shop.c.get("/admin/artworks").text


def test_sold_work_leaves_every_buyable_view(shop):
    aid = shop.work()
    shop.json_status(aid, "sold")
    slug = shop.row(aid).slug

    def slugs(query):
        return [i["slug"] for i in shop.c.get(f"{API}/artworks?{query}").json()["items"]]

    for query in ("listing_type=sale", "sort=price_asc", "sort=price_desc", "min_price=1",
                  "max_price=99999999"):
        assert slugs(query) == [], query
    assert slugs("listing_type=display") == [slug]  # PRD §1: sold works are on display
    featured = shop.c.get(f"{API}/artworks/featured").json()
    assert featured["sale"] == []
    assert [(c["slug"], c["badge"]) for c in featured["display"]] == [(slug, "Sold")]


@pytest.mark.parametrize("listing_type", ["sale", "auction", "display"])
def test_badge_says_sold_whatever_the_listing_says(listing_type):
    assert compute_badge(listing_type, "sold", False) == "Sold"
    assert compute_badge(listing_type, "published", True) == "Sold"


def test_seeded_sold_works_follow_rule_20(harness, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import seed_dev

    env = {"SEED_ADMIN_EMAIL": "a@example.com", "SEED_ADMIN_PASSWORD": "pw-123456789",
           "SEED_USER_PASSWORD": "pw-123456789"}

    async def go():
        for _ in range(2):  # a re-run must not lose or duplicate anything
            async with harness.session() as s:
                await seed_dev.seed(s, env)
                await s.commit()
        async with harness.session() as s:
            return (await s.execute(select(Artwork).where(Artwork.sold.is_(True)))).scalars().all()

    sold = harness.run(go())
    assert len(sold) == 2
    for a in sold:
        assert (a.status, listing(a)) == (ArtworkStatus.sold, DISPLAY)
        assert a.sold_price is not None and a.sold_at is not None
        assert (a.listing_type_before_sale, money(a.price_before_sale)) == (
            ListingType.sale, money(a.sold_price))


# ---- migration ----

def alembic_config(buffer=None):
    config = Config(str(ROOT / "alembic.ini"), output_buffer=buffer)
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


def migration_module():
    spec = importlib.util.spec_from_file_location(
        "sold_migration", next((ROOT / "migrations" / "versions").glob(f"{REVISION}_*.py"))
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_single_head_and_sql():
    script = ScriptDirectory.from_config(alembic_config())
    # Later migrations chain after this one; it must stay on the single line of history.
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    assert script.get_revision(REVISION).down_revision == "a7d3c9e5b1f4"
    buffer = io.StringIO()
    command.upgrade(alembic_config(buffer), f"a7d3c9e5b1f4:{REVISION}", sql=True)
    sql = buffer.getvalue()
    assert "price_before_sale NUMERIC(12, 2)" in sql and "UPDATE artworks" in sql
    assert "CREATE TYPE" not in sql  # listing_type already exists


def run_sql(shop, *statements):
    async def go():
        async with shop.h.session() as s:
            for statement in statements:
                await s.execute(text(statement))
            await s.commit()

    shop.h.run(go())


def test_backfill_repairs_existing_rows(shop):
    broken = shop.work(status=ArtworkStatus.sold, updated_at=WHEN)
    unpriced = shop.work(status=ArtworkStatus.sold, price=None, updated_at=WHEN)
    seeded = shop.work(sold=True, sold_price=Decimal("7"), sold_at=WHEN,
                       status=ArtworkStatus.published)
    hidden = shop.work(status=ArtworkStatus.unlisted, sold=True)
    live = shop.work()
    run_sql(shop, *migration_module().BACKFILL_SQL)
    run_sql(shop, *migration_module().BACKFILL_SQL)  # repeating it changes nothing

    a = shop.row(broken)
    assert (a.status, listing(a), sale(a)) == (
        ArtworkStatus.sold, DISPLAY, (True, Decimal("45000.00"), True))
    assert a.sold_at.replace(tzinfo=timezone.utc) == WHEN
    assert (a.listing_type_before_sale, money(a.price_before_sale)) == (
        ListingType.sale, Decimal("45000.00"))
    assert sale(shop.row(unpriced)) == (True, None, True)
    a = shop.row(seeded)
    assert (a.status, listing(a), money(a.sold_price)) == (ArtworkStatus.sold, DISPLAY, Decimal("7"))
    a = shop.row(hidden)
    assert (a.status, listing(a), a.sold) == (ArtworkStatus.unlisted, DISPLAY, True)
    a = shop.row(live)
    assert (listing(a), sale(a), a.listing_type_before_sale) == (FOR_SALE, NOT_SOLD, None)


def test_downgrade_sql_puts_the_listed_price_back_only_where_recorded(shop):
    aid = shop.work()
    shop.panel_status(aid, "sold", sold_price="1")
    run_sql(shop, migration_module().RESTORE_SQL)
    a = shop.row(aid)
    assert (a.status, listing(a), sale(a)[:2]) == (
        ArtworkStatus.sold, FOR_SALE, (True, Decimal("1.00")))
