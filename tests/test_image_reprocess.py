"""Step 4 of issue #108: re-process existing images (watermark, 1600px cap). Fakes only. The
script must never change anything without --confirm and never without a verified backup."""
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

from app.models.application_work import ApplicationWork
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.services.image_backup import LocalDirTarget, backup_images
from app.services.image_migration import Fetched
from app.services.image_reprocess import reprocess_images
from app.services.storage import StorageError
from tests.fakes import InMemoryStorage
from tests.test_artwork_images_service import artwork, images, setup_artwork

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "reprocess_images.py"


def load_script():
    spec = importlib.util.spec_from_file_location("reprocess_images_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["reprocess_images_script"] = mod
    spec.loader.exec_module(mod)
    return mod


def webp(size, colour=(90, 140, 200)):
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, "WEBP", quality=85)
    return buf.getvalue()


class World:
    def __init__(self, tmp_path):
        self.st = InMemoryStorage(provider="r2", base="https://r2.test")
        self.backup = LocalDirTarget(tmp_path / "bk")
        self.log = tmp_path / "log.jsonl"
        self.n = 0

    def fetch(self, url):
        key = url[len(self.st.base) + 1:]
        if key not in self.st.objects:
            raise StorageError("404")
        data, ct = self.st.objects[key]
        return Fetched(data, ct)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def legacy(h, w, aid, *, size=(2400, 1600), primary=True, protected=False):
    """A pre-protection image: 2400px, unmarked, row without protected_at."""
    w.n += 1
    fk, pk = f"staging/artworks/full{w.n}.webp", f"staging/artworks/prev{w.n}.webp"
    full = w.st.put(fk, webp(size), "image/webp")
    prev = w.st.put(pk, webp((800, 533)), "image/webp")

    async def go():
        from datetime import datetime, timezone

        async with h.session() as s:
            row = ArtworkImage(
                artwork_id=aid, url=full, preview_url=prev, storage_provider="r2", storage_key=fk,
                preview_storage_key=pk, is_primary=primary, sort_order=w.n,
                width_px=size[0], height_px=size[1],
                protected_at=datetime.now(timezone.utc) if protected else None,
            )
            s.add(row)
            if primary:
                a = (await s.execute(select(Artwork).where(Artwork.id == aid))).scalars().one()
                a.primary_image_url = full
            await s.commit()
            return row.id

    return h.run(go())


def do_backup(h, w):
    async def go():
        async with h.session() as s:
            return await backup_images(s, w.st, w.backup, fetch=w.fetch)

    r = h.run(go())
    assert r.complete, r.lines()


def run(h, w, **kw):
    kw.setdefault("log_path", w.log)

    async def go():
        async with h.session() as s:
            return await reprocess_images(s, w.st, w.backup, fetch=w.fetch, **kw)

    return h.run(go())


def row(h, iid):
    async def go():
        async with h.session() as s:
            return (await s.execute(select(ArtworkImage).where(ArtworkImage.id == iid))).scalars().one()

    return h.run(go())


def test_dry_run_is_the_default_and_changes_nothing(harness, world):
    aid = setup_artwork(harness)
    iid = legacy(harness, world, aid)
    do_backup(harness, world)
    before, objects = row(harness, iid).url, dict(world.st.objects)

    r = run(harness, world)  # no confirm
    assert r.dry_run and (r.images_candidates, r.images_reprocessed) == (1, 0)
    assert r.would_reprocess == 1
    assert row(harness, iid).url == before and world.st.objects == objects and world.st.deleted == []
    assert not world.log.exists()
    assert any("DRY RUN" in line for line in r.lines())


def test_dry_run_shows_a_sample_of_before_and_after_sizes(harness, world):
    aid = setup_artwork(harness)
    for _ in range(5):
        legacy(harness, world, aid, primary=False)
    do_backup(harness, world)
    r = run(harness, world)
    assert len(r.samples) == 3
    for s in r.samples:
        assert s.full_before > 0 and s.full_after > 0 and s.preview_before > 0 and s.preview_after > 0
    text = "\n".join(r.lines())
    assert "sample" in text.lower() and "->" in text


def test_dry_run_reports_images_whose_backup_is_missing(harness, world):
    aid = setup_artwork(harness)
    legacy(harness, world, aid)
    r = run(harness, world)  # no backup taken
    assert r.blocked_no_backup == 1 and r.would_reprocess == 0


def test_confirm_refuses_without_a_verified_backup_and_changes_nothing(harness, world):
    aid = setup_artwork(harness)
    iid = legacy(harness, world, aid)
    before, objects = row(harness, iid).url, dict(world.st.objects)
    r = run(harness, world, confirm=True)
    assert r.images_reprocessed == 0 and r.blocked_no_backup == 1
    assert row(harness, iid).url == before and world.st.objects == objects and world.st.deleted == []


def test_confirm_writes_new_keys_updates_rows_and_keeps_old_objects(harness, world):
    aid = setup_artwork(harness)
    iid = legacy(harness, world, aid)
    old = row(harness, iid)
    old_keys = (old.storage_key, old.preview_storage_key)
    do_backup(harness, world)

    r = run(harness, world, confirm=True)
    assert (r.images_reprocessed, r.errors) == (1, [])
    new = row(harness, iid)
    assert new.protected_at is not None
    assert new.storage_key not in old_keys and new.preview_storage_key not in old_keys
    assert new.storage_key.startswith("staging/artworks/") and new.storage_key.endswith(".webp")
    assert new.url == world.st.public_url(new.storage_key)
    assert new.preview_url == world.st.public_url(new.preview_storage_key)
    full = Image.open(io.BytesIO(world.st.objects[new.storage_key][0]))
    assert full.size == (1600, 1067) and (new.width_px, new.height_px) == (1600, 1067)
    assert Image.open(io.BytesIO(world.st.objects[new.preview_storage_key][0])).size[0] <= 800
    assert dict(full.getexif())[0x8298].endswith(" - Canvico")
    assert artwork(harness, aid).primary_image_url == new.url
    # old public objects stay until --delete-old
    assert all(k in world.st.objects for k in old_keys) and world.st.deleted == []
    entry = json.loads(world.log.read_text().splitlines()[0])
    assert entry["image_id"] == str(iid) and entry["old_key"] == old_keys[0]
    assert entry["new_key"] == new.storage_key


def test_rerun_skips_protected_images(harness, world):
    aid = setup_artwork(harness)
    legacy(harness, world, aid)
    legacy(harness, world, aid, primary=False, protected=True)  # already marked: never marked twice
    do_backup(harness, world)
    r1 = run(harness, world, confirm=True)
    puts = dict(world.st.objects)
    r2 = run(harness, world, confirm=True)
    assert (r1.images_candidates, r1.images_reprocessed) == (1, 1)
    assert (r2.images_candidates, r2.images_reprocessed) == (0, 0) and world.st.objects == puts


def test_delete_old_only_after_row_update_and_backup(harness, world):
    aid = setup_artwork(harness)
    iid = legacy(harness, world, aid)
    old = row(harness, iid)
    old_keys = [old.storage_key, old.preview_storage_key]
    do_backup(harness, world)
    r = run(harness, world, confirm=True, delete_old=True)
    assert r.old_objects_deleted == 2 and sorted(world.st.deleted) == sorted(old_keys)
    assert all(k not in world.st.objects for k in old_keys)
    assert all((Path(world.backup.location) / k).exists() for k in old_keys)  # backup untouched
    new = row(harness, iid)
    assert new.storage_key in world.st.objects


def test_delete_old_requires_confirm(harness, world):
    aid = setup_artwork(harness)
    legacy(harness, world, aid)
    do_backup(harness, world)
    r = run(harness, world, delete_old=True)  # dry run
    assert world.st.deleted == [] and r.old_objects_deleted == 0


def test_application_work_sharing_the_objects_follows_the_new_keys(harness, world):
    aid = setup_artwork(harness)
    iid = legacy(harness, world, aid)
    old = row(harness, iid)

    async def seed():
        from app.models.artist_application import ArtistApplication
        from app.models.user import User

        async with harness.session() as s:
            u = User(email="w@x.test", full_name="W")
            s.add(u)
            await s.flush()
            a = ArtistApplication(user_id=u.id, full_name="W")
            s.add(a)
            await s.flush()
            s.add(ApplicationWork(
                application_id=a.id, slot_index=0, title="t", image_url=old.url,
                preview_url=old.preview_url, storage_provider="r2", storage_key=old.storage_key,
                preview_storage_key=old.preview_storage_key))
            await s.commit()

    harness.run(seed())
    do_backup(harness, world)
    r = run(harness, world, confirm=True, delete_old=True)
    assert r.errors == [] and r.old_objects_deleted == 2

    async def read():
        async with harness.session() as s:
            return (await s.execute(select(ApplicationWork))).scalars().one()

    work, new = harness.run(read()), row(harness, iid)
    assert work.storage_key == new.storage_key and work.image_url == new.url
    assert work.protected_at is not None


def test_external_and_foreign_rows_are_left_alone(harness, world):
    aid = setup_artwork(harness)

    async def go():
        async with harness.session() as s:
            s.add(ArtworkImage(artwork_id=aid, url="https://upload.wikimedia.org/x.jpg", sort_order=9))
            await s.commit()

    harness.run(go())
    r = run(harness, world, confirm=True)
    assert r.images_candidates == 0 and r.images_reprocessed == 0


def test_a_failing_image_is_reported_and_cleans_up_its_new_objects(harness, world):
    aid = setup_artwork(harness)
    good = legacy(harness, world, aid)
    bad = legacy(harness, world, aid, primary=False)
    do_backup(harness, world)
    bad_row = row(harness, bad)
    world.st.objects[bad_row.storage_key] = (b"not an image", "image/webp")  # corrupt source,
    world.backup.put(bad_row.storage_key, b"not an image", "image/webp")  # same bytes backed up
    r = run(harness, world, confirm=True)
    assert r.images_reprocessed == 1 and len(r.errors) == 1
    assert row(harness, good).protected_at is not None
    assert row(harness, bad).protected_at is None and row(harness, bad).storage_key == bad_row.storage_key


def test_limit_caps_the_work(harness, world):
    aid = setup_artwork(harness)
    for _ in range(3):
        legacy(harness, world, aid, primary=False)
    do_backup(harness, world)
    r = run(harness, world, confirm=True, limit=2)
    assert (r.images_candidates, r.images_reprocessed) == (3, 2)


def test_script_defaults_to_dry_run_and_names_the_confirm_flag():
    mod = load_script()
    args = mod.parse_args(["--source", "r2", "--backup-dir", "/x"])
    assert args.confirm is False and args.delete_old is False
    assert "--confirm" in mod.__doc__ and "NOT" in mod.__doc__
    with pytest.raises(SystemExit):
        mod.parse_args(["--source", "r2"])  # a backup location is mandatory
    with pytest.raises(SystemExit):
        mod.parse_args(["--source", "r2", "--backup-dir", "/x", "--delete-old"])  # needs --confirm


def test_script_requires_the_allow_env_for_confirm():
    mod = load_script()
    args = mod.parse_args(["--source", "r2", "--backup-dir", "/x", "--confirm"])
    with pytest.raises(mod.ReprocessRefused):
        mod.check_guard(args, {})
    mod.check_guard(args, {"ALLOW_REPROCESS": "1"})
    dry = mod.parse_args(["--source", "r2", "--backup-dir", "/x"])
    mod.check_guard(dry, {})
