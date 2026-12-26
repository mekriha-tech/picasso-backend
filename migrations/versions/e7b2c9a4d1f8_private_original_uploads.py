"""Private copy of each uploaded artwork file (issue #120)

Adds nullable original_* columns to artwork_images and application_works. Existing rows stay NULL
(their original was never stored).

Chained after d1a4c7e9b2f6 (display priority, PR #117), the head of main.

Revision ID: e7b2c9a4d1f8
Revises: d1a4c7e9b2f6
Create Date: 2026-12-24 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e7b2c9a4d1f8"
down_revision: Union[str, Sequence[str], None] = "d1a4c7e9b2f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("artwork_images", "application_works")
COLUMNS = (
    ("original_storage_provider", sa.Text),
    ("original_storage_key", sa.Text),
    ("original_width_px", sa.Integer),
    ("original_height_px", sa.Integer),
    ("original_size_bytes", sa.Integer),
)


def upgrade() -> None:
    for table in TABLES:
        for name, type_ in COLUMNS:
            op.add_column(table, sa.Column(name, type_(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        for name, _ in reversed(COLUMNS):
            op.drop_column(table, name)
