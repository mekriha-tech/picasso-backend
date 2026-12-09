"""create orders, payments and payment_events (PRD 3.7, issue #72)

PRD 3.7 plus: orders.shipping_phone, payments.provider_payment_id (set on capture), a unique
payments.order_id (one provider order per purchase), orders.amount > 0, and `payment_events`, the
ledger of processed webhook events (unique per provider and event id) that makes replays no-ops.

orders.auction_id has no foreign key because the auctions table does not exist yet (PRD build
step 5); the auctions migration adds it. The CHECK that an auction order names an auction is kept.

The three ENUM types are created explicitly and `create_type=False` is set on the column types, so
`create_table` does not try to create them a second time.

Downgrade drops the tables and the enum types (and every order with them).

Revision ID: c5a9e3d7b1f6
Revises: b4e8f1a6c2d7
Create Date: 2026-12-09 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c5a9e3d7b1f6'
down_revision: Union[str, Sequence[str], None] = 'b4e8f1a6c2d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


order_status = postgresql.ENUM(
    'pending_payment', 'paid', 'cancelled', 'refunded', 'fulfilled', name='order_status'
)
order_source = postgresql.ENUM('direct', 'auction', name='order_source')
payment_status = postgresql.ENUM(
    'created', 'authorized', 'captured', 'failed', 'refunded', name='payment_status'
)


def upgrade() -> None:
    bind = op.get_bind()
    for enum in (order_status, order_source, payment_status):
        enum.create(bind, checkfirst=True)
        enum.create_type = False

    op.create_table(
        'orders',
        sa.Column('id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('order_number', sa.Text(), nullable=False),
        sa.Column('buyer_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('artwork_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('artist_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('source', order_source, nullable=False),
        sa.Column('auction_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('status', order_status, server_default='pending_payment', nullable=False),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False),
        sa.Column('platform_fee', sa.Numeric(12, 2), server_default='0', nullable=False),
        sa.Column('artist_payout', sa.Numeric(12, 2), server_default='0', nullable=False),
        sa.Column('shipping_name', sa.Text(), nullable=True),
        sa.Column('shipping_phone', sa.Text(), nullable=True),
        sa.Column('shipping_address', postgresql.JSONB(), nullable=True),
        sa.Column('payment_due_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('fulfilled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "source <> 'auction' OR auction_id IS NOT NULL", name='auction_order_has_auction'
        ),
        sa.CheckConstraint('amount > 0', name='order_amount_positive'),
        sa.ForeignKeyConstraint(['buyer_id'], ['users.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['artwork_id'], ['artworks.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['artist_id'], ['artist_profiles.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('order_number'),
    )
    op.create_index(
        'one_live_order_per_artwork', 'orders', ['artwork_id'], unique=True,
        postgresql_where=sa.text("status IN ('pending_payment','paid','fulfilled')"),
    )
    op.create_index('orders_buyer_idx', 'orders', ['buyer_id', sa.text('created_at DESC')])
    op.create_index('orders_artist_idx', 'orders', ['artist_id', sa.text('created_at DESC')])
    op.create_index(
        'orders_pending_due_idx', 'orders', ['payment_due_at'],
        postgresql_where=sa.text("status = 'pending_payment'"),
    )

    op.create_table(
        'payments',
        sa.Column('id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('order_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('provider_ref', sa.Text(), nullable=True),
        sa.Column('provider_payment_id', sa.Text(), nullable=True),
        sa.Column('status', payment_status, server_default='created', nullable=False),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False),
        sa.Column('raw_payload', postgresql.JSONB(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['order_id'], ['orders.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('order_id'),
    )
    op.create_index('payments_provider_ref_idx', 'payments', ['provider', 'provider_ref'], unique=True)
    op.create_index('payments_provider_payment_idx', 'payments', ['provider', 'provider_payment_id'])

    op.create_table(
        'payment_events',
        sa.Column('id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('event_id', sa.Text(), nullable=False),
        sa.Column('event_type', sa.Text(), nullable=False),
        sa.Column('order_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('outcome', sa.Text(), nullable=False),
        sa.Column('detail', postgresql.JSONB(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['order_id'], ['orders.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'event_id', name='payment_events_provider_event_key'),
    )


def downgrade() -> None:
    op.drop_table('payment_events')
    op.drop_index('payments_provider_payment_idx', table_name='payments')
    op.drop_index('payments_provider_ref_idx', table_name='payments')
    op.drop_table('payments')
    op.drop_index('orders_pending_due_idx', table_name='orders')
    op.drop_index('orders_artist_idx', table_name='orders')
    op.drop_index('orders_buyer_idx', table_name='orders')
    op.drop_index('one_live_order_per_artwork', table_name='orders')
    op.drop_table('orders')
    bind = op.get_bind()
    for enum in (payment_status, order_source, order_status):
        enum.drop(bind, checkfirst=True)
