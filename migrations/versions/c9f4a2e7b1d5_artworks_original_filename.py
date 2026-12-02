"""artworks.original_filename (bulk upload: match CSV rows to drafts)

Revision ID: c9f4a2e7b1d5
Revises: b8e2f4a6c1d3
Create Date: 2026-12-02 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c9f4a2e7b1d5'
down_revision: Union[str, Sequence[str], None] = 'b8e2f4a6c1d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Nullable, no default: a metadata-only change in Postgres.
    op.add_column('artworks', sa.Column('original_filename', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('artworks', 'original_filename')
