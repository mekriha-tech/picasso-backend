"""Artwork subject and series (issue #126)

Adds nullable artworks.subject (CHECK: the fixed list) and artworks.series. Existing rows keep
NULL in both.

Revision ID: b6e2d9f4a1c8
Revises: f3a9c1d7b5e2
Create Date: 2026-12-27 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b6e2d9f4a1c8"
down_revision: Union[str, Sequence[str], None] = "f3a9c1d7b5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("artworks", sa.Column("subject", sa.Text(), nullable=True))
    op.add_column("artworks", sa.Column("series", sa.Text(), nullable=True))
    op.create_check_constraint(
        "artworks_subject_values",
        "artworks",
        "subject IN ('Landscape', 'Nature', 'Portrait', 'Figurative', 'Abstract', "
        "'Still life', 'Cityscape', 'Spiritual', 'Other')",
    )


def downgrade() -> None:
    op.drop_constraint("artworks_subject_values", "artworks", type_="check")
    op.drop_column("artworks", "series")
    op.drop_column("artworks", "subject")
