"""Issue #111, step 4: re-processing also marks and fingerprints; --fingerprint-only records the
perceptual hash and changes no stored file. Fakes only: no real storage, no real database."""
import io

import pytest
from PIL import Image
from sqlalchemy import select

from app.models.image_fingerprint import MARK_ALGORITHM, PHASH_ALGORITHM, ImageFingerprint
from app.services import forensic_mark
from app.services.image_reprocess import ReprocessRefused, backfill_fingerprints
from tests.test_artwork_images_service import setup_artwork
from tests.test_image_reprocess import (  # noqa: F401  (fixtures and helpers)
    do_backup, legacy, load_script, row, run, world,
)


def registry(h):
    async def go():
        async with h.session() as s:
            return list((await s.execute(select(ImageFingerprint))).scalars().all())

    return h.run(go())


def backfill(h, w, **kw):
    async def go():
        async with h.session() as s:
            return await backfill_fingerprints(s, w.st, w.backup, fetch=w.fetch, **kw)

    return h.run(go())


# ---- extended re-process ----

def test_reprocess_marks_the_new_files_and_records_mark_and_hash(harness, world):
    iid = legacy(harness, world, setup_artwork(harness), size=(1800, 1200))
    do_backup(harness, world)
    r = run(harness, world, confirm=True)
    assert (r.images_reprocessed, r.fingerprints_recorded, r.errors) == (1, 1, [])
    recorded = {f.algorithm: f for f in registry(harness)}
    assert set(recorded) == {MARK_ALGORITHM, PHASH_ALGORITHM}
    assert all(f.artwork_image_id == iid and f.source == "reprocess" for f in recorded.values())
    new = row(harness, iid)
    stored = Image.open(io.BytesIO(world.st.objects[new.storage_key][0])).convert("RGB")
    assert forensic_mark.detect(stored).mark_id == recorded[MARK_ALGORITHM].hash


def test_reprocess_dry_run_records_nothing(harness, world):
    legacy(harness, world, setup_artwork(harness))
    do_backup(harness, world)
    r = run(harness, world)
    assert r.would_reprocess == 1 and registry(harness) == []


def test_reprocess_without_a_backup_records_nothing(harness, world):
    legacy(harness, world, setup_artwork(harness))
    run(harness, world, confirm=True)
    assert registry(harness) == []


# ---- fingerprint-only ----

def test_fingerprint_only_dry_run_is_the_default_and_writes_nothing(harness, world):
    legacy(harness, world, setup_artwork(harness))
    do_backup(harness, world)
    r = backfill(harness, world)
    assert r.dry_run and (r.images_candidates, r.would_record, r.recorded) == (1, 1, 0)
    assert registry(harness) == []
    assert any("DRY RUN" in line for line in r.lines())


def test_fingerprint_only_refuses_images_that_are_not_in_the_backup(harness, world):
    legacy(harness, world, setup_artwork(harness))
    r = backfill(harness, world, confirm=True)  # no backup taken
    assert (r.recorded, r.blocked_no_backup) == (0, 1) and registry(harness) == []


def test_fingerprint_only_records_hashes_and_changes_no_file_or_row(harness, world):
    aid = setup_artwork(harness)
    ids = [legacy(harness, world, aid, primary=i == 0) for i in range(3)]
    do_backup(harness, world)
    objects, rows_before = dict(world.st.objects), {i: row(harness, i).url for i in ids}
    r = backfill(harness, world, confirm=True)
    assert (r.recorded, r.errors) == (3, [])
    got = registry(harness)
    assert {f.artwork_image_id for f in got} == set(ids)
    assert all(f.algorithm == PHASH_ALGORITHM and f.source == "backfill" and f.artwork_id == aid for f in got)
    assert world.st.objects == objects and world.st.deleted == []
    assert {i: row(harness, i).url for i in ids} == rows_before
    assert all(row(harness, i).protected_at is None for i in ids)  # still to be re-processed


def test_fingerprint_only_is_resumable_and_idempotent(harness, world):
    aid = setup_artwork(harness)
    for i in range(3):
        legacy(harness, world, aid, primary=i == 0)
    do_backup(harness, world)
    assert backfill(harness, world, confirm=True, limit=2).recorded == 2
    again = backfill(harness, world, confirm=True)
    assert (again.images_candidates, again.recorded) == (1, 1)
    assert backfill(harness, world, confirm=True).images_candidates == 0
    assert len(registry(harness)) == 3


def test_fingerprint_only_skips_files_not_owned_by_this_environment(harness, world):
    legacy(harness, world, setup_artwork(harness))
    do_backup(harness, world)
    world.st.key_prefix = "production"  # the stored keys are under "staging"
    r = backfill(harness, world, confirm=True)
    assert (r.recorded, r.skipped_not_owned) == (0, 1)


def test_reprocess_after_fingerprint_only_keeps_both_hashes(harness, world):
    iid = legacy(harness, world, setup_artwork(harness))
    do_backup(harness, world)
    backfill(harness, world, confirm=True)
    run(harness, world, confirm=True)
    kinds = sorted((f.algorithm, f.source) for f in registry(harness) if f.artwork_image_id == iid)
    assert kinds == [("mark-v1", "reprocess"), ("phash64-v1", "backfill"), ("phash64-v1", "reprocess")]


def test_fingerprint_only_needs_a_configured_store(harness, world):
    world.st.configured = False
    with pytest.raises(ReprocessRefused):
        backfill(harness, world)


# ---- the script keeps every guard ----

def test_script_fingerprint_only_keeps_dry_run_backup_and_allow_guards(monkeypatch):
    monkeypatch.delenv("ALLOW_REPROCESS", raising=False)
    mod = load_script()
    args = mod.parse_args(["--source", "r2", "--backup-dir", "/x", "--fingerprint-only"])
    assert args.fingerprint_only and args.confirm is False  # dry run by default
    with pytest.raises(SystemExit):
        mod.parse_args(["--source", "r2", "--fingerprint-only"])  # a backup location is still mandatory
    with pytest.raises(SystemExit):
        mod.parse_args(["--source", "r2", "--backup-dir", "/x", "--fingerprint-only", "--confirm", "--delete-old"])
    applying = mod.parse_args(["--source", "r2", "--backup-dir", "/x", "--fingerprint-only", "--confirm"])
    with pytest.raises(mod.ReprocessRefused):
        mod.check_guard(applying, {})
    mod.check_guard(applying, {"ALLOW_REPROCESS": "1"})
    assert mod.main(["--source", "r2", "--backup-dir", "/x", "--fingerprint-only", "--confirm"]) == 2
