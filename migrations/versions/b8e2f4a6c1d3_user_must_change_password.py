"""users.must_change_password (temporary-password flow)

Revision ID: b8e2f4a6c1d3
Revises: f7a9c1e3b5d2
Create Date: 2026-12-01 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b8e2f4a6c1d3'
down_revision: Union[str, Sequence[str], None] = 'f7a9c1e3b5d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # server_default backfills every existing row with false.
    op.add_column(
        'users',
        sa.Column('must_change_password', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('users', 'must_change_password')
