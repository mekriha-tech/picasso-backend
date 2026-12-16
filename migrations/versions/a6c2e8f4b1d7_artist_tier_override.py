"""artist_profiles.tier_override: admin-set artist tier (issue #104)

Additive and nullable. NULL means "automatic": Master when years_practising >= 15, else Emerging
(computed on read, app/services/artist_tier.py). No backfill is needed or wanted: every existing
artist starts on automatic, so nothing is stored that could go stale.

Chained after f6b2d8e0a3c5 (shipping quotes, PR #106), the head of main.

Revision ID: a6c2e8f4b1d7
Revises: f6b2d8e0a3c5
Create Date: 2026-12-15 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a6c2e8f4b1d7"
down_revision: Union[str, Sequence[str], None] = "f6b2d8e0a3c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("artist_profiles", sa.Column("tier_override", sa.Text(), nullable=True))
    op.create_check_constraint(
        "artist_profiles_tier_override_check",
        "artist_profiles",
        "tier_override IS NULL OR tier_override IN ('master', 'emerging')",
    )


def downgrade() -> None:
    op.drop_constraint("artist_profiles_tier_override_check", "artist_profiles", type_="check")
    op.drop_column("artist_profiles", "tier_override")
