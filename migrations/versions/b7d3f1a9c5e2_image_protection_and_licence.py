"""Image protection marker and artist licence acceptance (issue #108)

Additive and nullable only; no backfill.
- artwork_images.protected_at / application_works.protected_at: set when the stored objects carry
  the watermark and copyright tag. NULL on every existing row, which is exactly what the
  re-process script selects.
- artist_profiles / artist_applications .licence_accepted_at + .licence_terms_version: when an
  artist confirmed the licence statement and which terms version.

Chained after a6c2e8f4b1d7 (artist tiers, PR #107), the head of main.

Revision ID: b7d3f1a9c5e2
Revises: a6c2e8f4b1d7
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b7d3f1a9c5e2"
down_revision: Union[str, Sequence[str], None] = "a6c2e8f4b1d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("artwork_images", sa.Column("protected_at", _TZ, nullable=True))
    op.add_column("application_works", sa.Column("protected_at", _TZ, nullable=True))
    for table in ("artist_profiles", "artist_applications"):
        op.add_column(table, sa.Column("licence_accepted_at", _TZ, nullable=True))
        op.add_column(table, sa.Column("licence_terms_version", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in ("artist_applications", "artist_profiles"):
        op.drop_column(table, "licence_terms_version")
        op.drop_column(table, "licence_accepted_at")
    op.drop_column("application_works", "protected_at")
    op.drop_column("artwork_images", "protected_at")
