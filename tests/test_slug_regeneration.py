"""Issue #55 item 1: an artwork's slug follows its title only while it has never been published
(`published_at` is the record). SQLite stands in for Postgres."""
import importlib.util
import io
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import event, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.models.artwork import Artwork, ArtworkStatus
from app.services import artwork_admin
from app.services import artworks as artworks_service
from tests.test_admin_bulk_artworks import panel, sheet  # noqa: F401
from tests.test_artist_identity import api, h, storage  # noqa: F401
from tests.test_studio_artworks import BASE, me, mk_art, row  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)
REVISION = "e2a7c4f9b6d1"


def get(harness, aid) -> Artwork:
    async def go():
        async with harness.session() as s:
            return (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()

    return harness.run(go())


def retitle(harness, aid, title):
    async def go():
        async with harness.session() as s:
            art = await artworks_service.get_artwork_by_id(s, aid)
            values = artwork_admin.form_values(art)
            values["title"] = title
            await artwork_admin.update_artwork(s, art, values)

    harness.run(go())
    return get(harness, aid)


def set_status(harness, aid, status):
    async def go():
        async with harness.session() as s:
            art = await artworks_service.get_artwork_by_id(s, aid)
            await artworks_service.set_artwork_status(s, art, status)

    harness.run(go())


def make(harness, title="Old Name", slug="old-name", status=ArtworkStatus.draft, **extra):
    artist = harness.make_artist(f"A {uuid.uuid4().hex[:6]}")
    aid = harness.make_artwork(artist, title=title, slug=slug, status=status)
    if extra:
        async def go():
            async with harness.session() as s:
                art = (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()
                for key, value in extra.items():
                    setattr(art, key, value)
                await s.commit()

        harness.run(go())
    return aid


# ---- the rule ---------------------------------------------------------------------------------

def test_never_published_draft_follows_its_title(harness):
    aid = make(harness)
    assert retitle(harness, aid, "Monsoon Light").slug == "monsoon-light"
    assert retitle(harness, aid, "Dusk").slug == "dusk"


@pytest.mark.parametrize("status", [ArtworkStatus.unlisted, ArtworkStatus.removed])
def test_never_published_non_public_status_follows_its_title(harness, status):
    aid = make(harness, status=status)
    assert retitle(harness, aid, "New Name").slug == "new-name"


@pytest.mark.parametrize("status", list(ArtworkStatus))
def test_once_published_the_slug_is_fixed_in_every_status(harness, status):
    aid = make(harness, status=status, published_at=WHEN)
    art = retitle(harness, aid, "New Name")
    assert (art.title, art.slug) == ("New Name", "old-name")


@pytest.mark.parametrize(
    "status", [ArtworkStatus.published, ArtworkStatus.reserved, ArtworkStatus.sold]
)
def test_public_status_without_a_publish_date_is_still_fixed(harness, status):
    aid = make(harness, status=status)
    assert retitle(harness, aid, "New Name").slug == "old-name"


def test_a_draft_with_sale_evidence_is_fixed(harness):
    aid = make(harness, sold=True)
    assert retitle(harness, aid, "New Name").slug == "old-name"


@pytest.mark.parametrize("back_to", ["unlisted", "draft"])
def test_slug_stays_fixed_after_unlist_or_draft_and_republish(harness, image_bytes, back_to):
    aid = make(harness)
    add_image(harness, aid)
    set_status(harness, aid, "published")
    set_status(harness, aid, back_to)
    assert retitle(harness, aid, "Second Name").slug == "old-name"
    set_status(harness, aid, "published")
    assert retitle(harness, aid, "Third Name").slug == "old-name"


def add_image(harness, aid):
    from app.models.artwork_image import ArtworkImage

    async def go():
        async with harness.session() as s:
            s.add(ArtworkImage(artwork_id=aid, url="https://x/1.webp", sort_order=0, is_primary=True))
            await s.commit()

    harness.run(go())


@pytest.mark.parametrize("title", ["Blue", "BLUE", "  Blue!  "])
def test_same_slug_text_never_appends_a_suffix(harness, title):
    aid = make(harness, title="Blue", slug="blue")
    assert retitle(harness, aid, title).slug == "blue"


def test_unchanged_title_leaves_a_mismatched_slug_alone(harness):
    aid = make(harness, title="Harbour", slug="img-1234")
    assert retitle(harness, aid, "Harbour").slug == "img-1234"


def test_collisions_get_a_suffix_and_own_slug_is_not_a_collision(harness):
    make(harness, title="Blue", slug="blue", published_at=WHEN)
    aid = make(harness)
    assert retitle(harness, aid, "Blue").slug == "blue-2"
    own = make(harness, title="Red 2", slug="red-2")
    make(harness, title="Red", slug="red")
    assert retitle(harness, own, "Red").slug == "red-2"


def test_a_concurrently_taken_slug_is_retried(harness, monkeypatch):
    make(harness, title="Taken", slug="taken")
    aid = make(harness)
    real, calls = artwork_admin.generate_unique_slug, []

    def stale_first(base_text, existing):
        calls.append(base_text)
        return real(base_text, set() if len(calls) == 1 else existing)

    monkeypatch.setattr(artwork_admin, "generate_unique_slug", stale_first)
    art = retitle(harness, aid, "Taken")
    assert (art.title, art.slug, len(calls)) == ("Taken", "taken-2", 2)


def test_publish_and_retitle_lock_the_row(harness):
    aid = make(harness)
    add_image(harness, aid)
    seen = []

    def capture(state):
        if state.is_select:
            seen.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", capture)
    try:
        for action in (lambda: retitle(harness, aid, "X"), lambda: set_status(harness, aid, "published")):
            seen.clear()
            action()
            assert any("FOR UPDATE" in s for s in seen), seen
    finally:
        event.remove(Session, "do_orm_execute", capture)


def test_a_stale_copy_does_not_retitle_the_slug_of_a_just_published_artwork(harness):
    aid = make(harness)
    add_image(harness, aid)

    async def go():
        async with harness.session() as s:
            stale = await artworks_service.get_artwork_by_id(s, aid)
            await s.commit()
            async with harness.session() as other:
                fresh = await artworks_service.get_artwork_by_id(other, aid)
                await artworks_service.set_artwork_status(other, fresh, "published")
            values = artwork_admin.form_values(stale)
            values["title"] = "Late Retitle"
            await artwork_admin.update_artwork(s, stale, values)

    harness.run(go())
    assert get(harness, aid).slug == "old-name"


# ---- every write path ------------------------------------------------------------------------

def edit_form(panel, title):
    return {"artist_id": str(panel.artist_id), "title": title, "year": "2020", "medium": "Oil",
            "listing_type": "display", "price": ""}


def test_admin_panel_edit(panel):
    draft = panel.draft("IMG_1.jpg")
    assert draft.slug == "img-1"
    r = panel.post(f"/admin/artworks/{draft.id}/edit", edit_form(panel, "Harbour"))
    assert r.status_code == 303, r.text
    assert get(panel.h, draft.id).slug == "harbour"


def test_admin_panel_edit_of_published_keeps_slug(panel):
    draft = panel.draft("IMG_1.jpg")
    panel.save(panel.row(draft, year="2020", medium="Oil", publish=True))
    r = panel.post(f"/admin/artworks/{draft.id}/edit", edit_form(panel, "Harbour"))
    assert r.status_code == 303, r.text
    assert get(panel.h, draft.id).slug == "img-1"


def test_review_grid_retitle_and_publish_in_one_save(panel):
    draft = panel.draft("IMG_1.jpg")
    r = panel.save(panel.row(draft, title="Harbour", year="2020", medium="Oil", publish=True))
    assert r.status_code == 200, r.text
    art = get(panel.h, draft.id)
    assert (art.slug, art.status) == ("harbour", ArtworkStatus.published)


def test_review_grid_rows_with_the_same_new_title_get_unique_slugs(panel):
    drafts = [panel.draft(f"{n}.jpg") for n in "abc"]
    r = panel.save(*[panel.row(d, title="Study") for d in drafts])
    assert r.status_code == 200, r.text
    assert [get(panel.h, d.id).slug for d in drafts] == ["study", "study-2", "study-3"]
    panel.save(*[panel.row(get(panel.h, d.id)) for d in drafts])  # re-save unchanged
    assert [get(panel.h, d.id).slug for d in drafts] == ["study", "study-2", "study-3"]


def test_csv_apply(panel):
    drafts = [panel.draft(f"{n}.jpg") for n in "ab"]
    preview = panel.preview(sheet("a.jpg,Study,,,,,,,,,", "b.jpg,Study,,,,,,,,,"))
    assert [get(panel.h, d.id).slug for d in drafts] == ["a", "b"]  # preview writes nothing
    assert panel.apply(preview).status_code == 200
    assert [get(panel.h, d.id).slug for d in drafts] == ["study", "study-2"]


def test_studio_patch_returns_the_new_slug(h, api, me):
    aid = mk_art(h, me.pid, slug="blue-hour")
    r = api.patch(f"{BASE}/{aid}", json={"title": "Night Ferry"}, headers=me.h)
    assert r.status_code == 200, r.text
    assert r.json()["slug"] == "night-ferry" == row(h, aid).slug


def test_studio_slug_fixed_after_publish_unlist_republish(h, api, me):
    aid = mk_art(h, me.pid, slug="blue-hour", images=1)
    set_status(h, aid, "published")  # approval is the admin's
    for step in ("unlist", "publish"):
        assert api.post(f"{BASE}/{aid}/{step}", headers=me.h).status_code == 200
        r = api.patch(f"{BASE}/{aid}", json={"title": f"After {step}"}, headers=me.h)
        assert r.status_code == 409  # approved: the artist can't retitle at all (issue #59)
        assert row(h, aid).slug == "blue-hour"
    assert retitle(h, aid, "Admin Rename").slug == "blue-hour"


# ---- migration backfill ----------------------------------------------------------------------

def alembic_config(buffer=None):
    config = Config(str(ROOT / "alembic.ini"), output_buffer=buffer)
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


def test_single_head_and_the_backfill_follows_the_previous_one():
    script = ScriptDirectory.from_config(alembic_config())
    assert len(script.get_heads()) == 1
    assert script.get_revision(REVISION).down_revision == "c9f4a2e7b1d5"


def test_migration_emits_the_backfill_sql():
    buffer = io.StringIO()
    command.upgrade(alembic_config(buffer), f"c9f4a2e7b1d5:{REVISION}", sql=True)
    sql = " ".join(buffer.getvalue().split())
    assert "UPDATE artworks SET published_at" in sql
    assert "published_at IS NULL" in sql and "status <> 'draft'" in sql


def test_backfill_marks_non_drafts_and_sold_drafts(harness):
    spec = importlib.util.spec_from_file_location(
        "backfill", next((ROOT / "migrations" / "versions").glob(f"{REVISION}_*.py"))
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    marked = [make(harness, slug=f"s-{s.value}", status=s) for s in ArtworkStatus
              if s != ArtworkStatus.draft]
    marked.append(make(harness, slug="sold-flag", sold=True))
    marked.append(make(harness, slug="sold-at", sold_at=WHEN))
    marked.append(make(harness, slug="deleted", status=ArtworkStatus.removed, deleted_at=WHEN))
    draft = make(harness, slug="plain-draft")
    dated = make(harness, slug="dated", status=ArtworkStatus.published, published_at=WHEN)

    async def go():
        async with harness.session() as s:
            await s.execute(text(migration.BACKFILL_SQL))
            await s.commit()

    harness.run(go())
    assert all(get(harness, a).published_at is not None for a in marked)
    assert get(harness, draft).published_at is None
    assert get(harness, dated).published_at.replace(tzinfo=timezone.utc) == WHEN
