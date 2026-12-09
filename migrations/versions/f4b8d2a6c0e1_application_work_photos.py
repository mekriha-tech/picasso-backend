"""application_works: uploaded photo storage metadata (issue #80)

Additive. Mirrors the storage columns of artwork_images so an uploaded sample-work photo can be
deleted from the right provider and carried over to the draft artwork on approval. All nullable:
NULL storage_* means image_url is an external link (every pre-existing row).

Chained after e3c7a9b1d5f2 (wishlist, PR #79). That PR must merge first.

Revision ID: f4b8d2a6c0e1
Revises: e3c7a9b1d5f2
Create Date: 2026-12-09 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f4b8d2a6c0e1"
down_revision: Union[str, Sequence[str], None] = "e3c7a9b1d5f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = ("preview_url", "storage_provider", "storage_key", "preview_storage_key")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column("application_works", sa.Column(name, sa.Text(), nullable=True))


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("application_works", name)
