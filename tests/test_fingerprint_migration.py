"""Migration c8e2a5d7f1b3 (issue #111): single head, additive, reversible. No Postgres needed:
the SQL is generated offline (`alembic upgrade --sql`)."""
import io
import os
from contextlib import redirect_stdout
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent
REVISION, PARENT = "c8e2a5d7f1b3", "b7d3f1a9c5e2"


def config():
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


def sql(direction, rng):
    buf = io.StringIO()
    cfg = config()
    with redirect_stdout(buf):
        (command.upgrade if direction == "up" else command.downgrade)(cfg, rng, sql=True)
    return buf.getvalue()


def test_the_migration_chain_has_one_head_and_ours_follows_image_protection():
    scripts = ScriptDirectory.from_config(config())
    heads = scripts.get_heads()
    assert len(heads) == 1  # later migrations may follow ours, but never a second head
    assert REVISION in {r.revision for r in scripts.walk_revisions(head=heads[0])}
    assert scripts.get_revision(REVISION).down_revision == PARENT


def test_upgrade_only_creates_the_registry_table_and_its_indexes():
    out = sql("up", f"{PARENT}:{REVISION}")
    assert "CREATE TABLE image_fingerprints" in out
    assert out.count("CREATE TABLE") == 1 and "ALTER TABLE" not in out and "DROP" not in out
    assert "CREATE TYPE" not in out  # no enum: nothing to create twice
    assert "ON DELETE SET NULL" in out and "length(hash) = 12" in out and "length(hash) = 16" in out
    assert "CREATE UNIQUE INDEX uq_image_fingerprints_mark ON image_fingerprints (hash) WHERE algorithm = 'mark-v1'" in out
    assert "INSERT" not in out and "UPDATE image_fingerprints" not in out  # no backfill in the migration


def test_downgrade_drops_exactly_what_upgrade_created():
    out = sql("down", f"{REVISION}:{PARENT}")
    assert "DROP TABLE image_fingerprints" in out
    for index in ("uq_image_fingerprints_mark", "ix_image_fingerprints_algorithm_hash",
                  "ix_image_fingerprints_artwork_image_id", "ix_image_fingerprints_application_work_id"):
        assert f"DROP INDEX {index}" in out
    assert out.count("DROP TABLE") == 1


def test_the_model_matches_the_migration_columns():
    from app.models.image_fingerprint import ImageFingerprint

    cols = {c.name for c in ImageFingerprint.__table__.columns}
    assert cols == {"id", "artwork_image_id", "application_work_id", "artwork_id", "artist_profile_id",
                    "algorithm", "hash", "source", "created_at"}
    out = sql("up", f"{PARENT}:{REVISION}")
    for name in cols:
        assert name in out
