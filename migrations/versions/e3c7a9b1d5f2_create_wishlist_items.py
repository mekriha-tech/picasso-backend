"""create wishlist_items (PRD 3.8, issue #77)

One row per (user, artwork), primary key (user_id, artwork_id) so a double add cannot duplicate.
Both foreign keys cascade: deleting a user or an artwork removes its wishlist rows. The index
serves "this user's list, newest added first" (keyset on created_at, artwork_id).

Additive only. Downgrade drops the table (and every wishlist with it).

Revision ID: e3c7a9b1d5f2
Revises: d6b2f8a4c1e7
Create Date: 2026-12-09 14:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e3c7a9b1d5f2'
down_revision: Union[str, Sequence[str], None] = 'd6b2f8a4c1e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'wishlist_items',
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('artwork_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['artwork_id'], ['artworks.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('user_id', 'artwork_id'),
    )
    op.create_index(
        'wishlist_items_user_recent', 'wishlist_items',
        ['user_id', sa.text('created_at DESC'), sa.text('artwork_id DESC')],
    )


def downgrade() -> None:
    op.drop_index('wishlist_items_user_recent', table_name='wishlist_items')
    op.drop_table('wishlist_items')
