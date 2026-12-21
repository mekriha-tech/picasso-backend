"""Image fingerprint registry (issue #111)

Additive only: one new table, nothing existing is changed and nothing is backfilled here (the
fingerprint-only backfill in scripts/reprocess_images.py fills it for old images).

- algorithm 'mark-v1': hash is the 12-hex-character id of the invisible watermark in the pixels.
- algorithm 'phash64-v1': hash is the 16-hex-character perceptual hash of the stored full image.
- artwork_image_id / application_work_id use ON DELETE SET NULL so the evidence outlives the
  image; artwork_id and artist_profile_id are plain copies (no foreign key) for the same reason.
- No enum type is created (CHECK constraints on text), so there is nothing to create twice.

Chained after b7d3f1a9c5e2 (image protection), the head of main.

Revision ID: c8e2a5d7f1b3
Revises: b7d3f1a9c5e2
Create Date: 2026-12-20 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "c8e2a5d7f1b3"
down_revision: Union[str, Sequence[str], None] = "b7d3f1a9c5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "image_fingerprints",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("artwork_image_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("artwork_images.id", ondelete="SET NULL"), nullable=True),
        sa.Column("application_work_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("application_works.id", ondelete="SET NULL"), nullable=True),
        sa.Column("artwork_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("artist_profile_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("algorithm", sa.Text(), nullable=False),
        sa.Column("hash", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default="upload"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("algorithm IN ('mark-v1', 'phash64-v1')", name="image_fingerprints_algorithm_check"),
        sa.CheckConstraint("source IN ('upload', 'reprocess', 'backfill')", name="image_fingerprints_source_check"),
        sa.CheckConstraint(
            "(algorithm = 'mark-v1' AND length(hash) = 12) OR (algorithm = 'phash64-v1' AND length(hash) = 16)",
            name="image_fingerprints_hash_length_check",
        ),
        sa.UniqueConstraint("artwork_image_id", "algorithm", "hash", name="uq_image_fingerprints_image_algorithm_hash"),
    )
    op.create_index("ix_image_fingerprints_algorithm_hash", "image_fingerprints", ["algorithm", "hash"])
    op.create_index("ix_image_fingerprints_artwork_image_id", "image_fingerprints", ["artwork_image_id"])
    op.create_index("ix_image_fingerprints_application_work_id", "image_fingerprints", ["application_work_id"])
    op.create_index(
        "uq_image_fingerprints_mark", "image_fingerprints", ["hash"], unique=True,
        postgresql_where=sa.text("algorithm = 'mark-v1'"),
    )


def downgrade() -> None:
    op.drop_index("uq_image_fingerprints_mark", table_name="image_fingerprints")
    op.drop_index("ix_image_fingerprints_application_work_id", table_name="image_fingerprints")
    op.drop_index("ix_image_fingerprints_artwork_image_id", table_name="image_fingerprints")
    op.drop_index("ix_image_fingerprints_algorithm_hash", table_name="image_fingerprints")
    op.drop_table("image_fingerprints")
