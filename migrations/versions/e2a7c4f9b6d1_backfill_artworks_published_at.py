"""backfill artworks.published_at (it now decides whether a slug may change)

Slugs follow the title only while `published_at` IS NULL (issue #55). Older rows can be public,
unlisted or removed without a date, or be a draft with a recorded sale: treat all of those as
already published. Data only, no schema change.

Revision ID: e2a7c4f9b6d1
Revises: c9f4a2e7b1d5
Create Date: 2026-12-07 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

revision: str = 'e2a7c4f9b6d1'
down_revision: Union[str, Sequence[str], None] = 'c9f4a2e7b1d5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The true first-publish time is unknown. The creation date keeps old works from jumping to the
# top of the "newest" ordering.
BACKFILL_SQL = """
UPDATE artworks
SET published_at = COALESCE(created_at, CURRENT_TIMESTAMP)
WHERE published_at IS NULL
  AND (status <> 'draft' OR sold OR sold_at IS NOT NULL)
"""


def upgrade() -> None:
    op.execute(BACKFILL_SQL)


def downgrade() -> None:
    # Nothing to undo: backfilled dates cannot be told apart, and keeping them is harmless.
    pass
