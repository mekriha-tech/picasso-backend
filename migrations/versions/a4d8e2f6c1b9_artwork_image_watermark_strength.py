"""Watermark strength chosen for each artwork image

Adds nullable artwork_images.watermark_strength. NULL = never recorded (all existing rows); an
image with a stored original and NULL was marked at the default 0.05.

Revision ID: a4d8e2f6c1b9
Revises: f3a9c1d7b5e2
Create Date: 2026-12-27 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a4d8e2f6c1b9"
down_revision: Union[str, Sequence[str], None] = "f3a9c1d7b5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("artwork_images", sa.Column("watermark_strength", sa.Numeric(3, 2), nullable=True))


def downgrade() -> None:
    op.drop_column("artwork_images", "watermark_strength")
