"""create shipping_quotes; orders gain shipping_amount, shipping_country, quote_id (issue #102)

Additive only. Existing orders are domestic: the server defaults give them shipping_amount 0 and
shipping_country 'IN', and code still running during the deploy keeps inserting valid rows.
`orders.amount` stays the total charged. No new enum types (status is TEXT with a CHECK).

Downgrade drops the quotes and the three columns. Run it only if no overseas order exists, or the
record of what was charged for shipping is lost.

Revision ID: e5a1c7d9b2f4
Revises: d8f1b3a5c7e9
Create Date: 2026-12-13 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e5a1c7d9b2f4'
down_revision: Union[str, Sequence[str], None] = 'd8f1b3a5c7e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OPEN = sa.text("status IN ('requested','quoted')")


def upgrade() -> None:
    op.create_table(
        'shipping_quotes',
        sa.Column('id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('buyer_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('artwork_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('status', sa.Text(), server_default='requested', nullable=False),
        sa.Column('shipping_name', sa.Text(), nullable=False),
        sa.Column('shipping_phone', sa.Text(), nullable=False),
        sa.Column('shipping_address', postgresql.JSONB(), nullable=False),
        sa.Column('country', sa.Text(), nullable=False),
        sa.Column('artwork_price', sa.Numeric(12, 2), nullable=True),
        sa.Column('shipping_amount', sa.Numeric(12, 2), nullable=True),
        sa.Column('owner_note', sa.Text(), nullable=True),
        sa.Column('decline_reason', sa.Text(), nullable=True),
        sa.Column('quoted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('quoted_by', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('duties_accepted_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "status IN ('requested','quoted','declined','expired','closed','paid')",
            name='shipping_quote_status',
        ),
        sa.CheckConstraint("length(country) = 2 AND country <> 'IN'", name='shipping_quote_overseas'),
        sa.CheckConstraint(
            "status NOT IN ('quoted','paid') OR (artwork_price IS NOT NULL "
            "AND shipping_amount IS NOT NULL AND expires_at IS NOT NULL)",
            name='shipping_quote_has_amounts',
        ),
        sa.CheckConstraint(
            "(artwork_price IS NULL OR artwork_price > 0) "
            "AND (shipping_amount IS NULL OR shipping_amount > 0)",
            name='shipping_quote_amounts_positive',
        ),
        sa.ForeignKeyConstraint(['buyer_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['artwork_id'], ['artworks.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['quoted_by'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'one_open_quote_per_buyer_artwork', 'shipping_quotes', ['buyer_id', 'artwork_id'],
        unique=True, postgresql_where=OPEN,
    )
    op.create_index('shipping_quotes_buyer_idx', 'shipping_quotes', ['buyer_id', sa.text('created_at DESC')])
    op.create_index('shipping_quotes_open_artwork_idx', 'shipping_quotes', ['artwork_id'], postgresql_where=OPEN)
    op.create_index('shipping_quotes_status_idx', 'shipping_quotes', ['status', 'created_at'])

    op.add_column('orders', sa.Column('shipping_amount', sa.Numeric(12, 2), server_default='0', nullable=False))
    op.add_column('orders', sa.Column('shipping_country', sa.Text(), server_default='IN', nullable=False))
    op.add_column('orders', sa.Column('quote_id', postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        'orders_quote_id_fkey', 'orders', 'shipping_quotes', ['quote_id'], ['id'], ondelete='RESTRICT'
    )
    op.create_check_constraint(
        'order_shipping_within_amount', 'orders', 'shipping_amount >= 0 AND shipping_amount < amount'
    )


def downgrade() -> None:
    op.drop_constraint('order_shipping_within_amount', 'orders', type_='check')
    op.drop_constraint('orders_quote_id_fkey', 'orders', type_='foreignkey')
    op.drop_column('orders', 'quote_id')
    op.drop_column('orders', 'shipping_country')
    op.drop_column('orders', 'shipping_amount')
    op.drop_table('shipping_quotes')
