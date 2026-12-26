"""Uploaded size of originals that were compressed to fit the storage provider's limit

Adds nullable original_compressed_from_bytes to artwork_images and application_works. NULL means
the stored original was not compressed (all existing rows).

Revision ID: f3a9c1d7b5e2
Revises: e7b2c9a4d1f8
Create Date: 2026-12-26 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f3a9c1d7b5e2"
down_revision: Union[str, Sequence[str], None] = "e7b2c9a4d1f8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("artwork_images", "application_works")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("original_compressed_from_bytes", sa.Integer(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "original_compressed_from_bytes")
