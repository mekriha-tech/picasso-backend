"""Admin-controlled artwork display order (issue #114)

Adds artworks.display_priority SMALLINT NOT NULL DEFAULT 0, CHECK between -100 and 100. Higher
shows earlier, negative goes last, 0 is normal. Every existing row takes 0, so nothing moves.

Chained after b7d3f1a9c5e2 (image protection, PR #110), the head of main when this was written.

Revision ID: d1a4c7e9b2f6
Revises: b7d3f1a9c5e2
Create Date: 2026-12-21 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d1a4c7e9b2f6"
down_revision: Union[str, Sequence[str], None] = "b7d3f1a9c5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "artworks",
        sa.Column("display_priority", sa.SmallInteger(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "artworks_display_priority_range", "artworks", "display_priority BETWEEN -100 AND 100"
    )


def downgrade() -> None:
    op.drop_constraint("artworks_display_priority_range", "artworks", type_="check")
    op.drop_column("artworks", "display_priority")
