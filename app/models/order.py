"""Orders and payments (PRD 3.7) plus `payment_events`, the processed-webhook ledger.

Money is NUMERIC(12,2). An order stores the price it was bought at; the artwork's own price is
cleared when the work is sold (rule 20), so the order is the record of what was charged.
"""
import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON, CheckConstraint, DateTime, Enum as SQLEnum, ForeignKey, Index, Numeric, Text,
    UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base

JSON_DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


class OrderStatus(str, enum.Enum):
    pending_payment = "pending_payment"
    paid = "paid"
    cancelled = "cancelled"
    refunded = "refunded"
    fulfilled = "fulfilled"


class OrderSource(str, enum.Enum):
    direct = "direct"
    auction = "auction"


class PaymentStatus(str, enum.Enum):
    created = "created"
    authorized = "authorized"
    captured = "captured"
    failed = "failed"
    refunded = "refunded"


LIVE_ORDER_STATUSES = (
    OrderStatus.pending_payment, OrderStatus.paid, OrderStatus.fulfilled,
)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    order_number: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    buyer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    artwork_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artworks.id", ondelete="RESTRICT"), nullable=False
    )
    artist_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artist_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    source: Mapped[OrderSource] = mapped_column(
        SQLEnum(OrderSource, name="order_source"), nullable=False
    )
    # No foreign key yet: the auctions table does not exist (PRD build step 5). Add it with the
    # auctions migration.
    auction_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    status: Mapped[OrderStatus] = mapped_column(
        SQLEnum(OrderStatus, name="order_status"), nullable=False,
        default=OrderStatus.pending_payment, server_default="pending_payment",
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    # Kept from the PRD schema; always 0 in v1 (no commission accounting, payouts are manual).
    platform_fee: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    artist_payout: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    # Part of `amount` (the total charged). 0 for domestic orders.
    shipping_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0"), server_default="0"
    )
    shipping_country: Mapped[str] = mapped_column(
        Text, nullable=False, default="IN", server_default="IN"
    )
    # The overseas shipping quote this order pays (issue #102); NULL for domestic checkout.
    quote_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("shipping_quotes.id", ondelete="RESTRICT", name="orders_quote_id_fkey"),
    )
    shipping_name: Mapped[str | None] = mapped_column(Text)
    shipping_phone: Mapped[str | None] = mapped_column(Text)
    shipping_address: Mapped[dict | None] = mapped_column(JSON_DOCUMENT)
    payment_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "source <> 'auction' OR auction_id IS NOT NULL", name="auction_order_has_auction"
        ),
        CheckConstraint("amount > 0", name="order_amount_positive"),
        CheckConstraint(
            "shipping_amount >= 0 AND shipping_amount < amount", name="order_shipping_within_amount"
        ),
        # Rule 19 safety net: at most one live order per artwork, whatever the row locks did.
        Index(
            "one_live_order_per_artwork", "artwork_id", unique=True,
            postgresql_where=text("status IN ('pending_payment','paid','fulfilled')"),
        ),
        Index("orders_buyer_idx", "buyer_id", text("created_at DESC")),
        Index("orders_artist_idx", "artist_id", text("created_at DESC")),
        # The expiry job's scan.
        Index(
            "orders_pending_due_idx", "payment_due_at",
            postgresql_where=text("status = 'pending_payment'"),
        ),
    )


class Payment(Base):
    """One row per order (a purchase has one provider order). `provider_ref` is the Razorpay
    order id; `provider_payment_id` is set only once a payment is captured. A captured payment
    on a cancelled order is the "paid, needs refund" case."""

    __tablename__ = "payments"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False,
        unique=True,
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    provider_ref: Mapped[str | None] = mapped_column(Text)
    provider_payment_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[PaymentStatus] = mapped_column(
        SQLEnum(PaymentStatus, name="payment_status"), nullable=False,
        default=PaymentStatus.created, server_default="created",
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    # A trimmed copy of the captured payment (ids, status, amount, method). No card, UPI or
    # contact details are stored.
    raw_payload: Mapped[dict | None] = mapped_column(JSON_DOCUMENT)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("payments_provider_ref_idx", "provider", "provider_ref", unique=True),
        Index("payments_provider_payment_idx", "provider", "provider_payment_id"),
    )


class PaymentEvent(Base):
    """Every webhook delivery handled, keyed by the provider's event id: the replay guard, and
    the list of anomalies (outcome starting with `anomaly_`) for the admin to look at."""

    __tablename__ = "payment_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    event_id: Mapped[str] = mapped_column(Text, nullable=False)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL")
    )
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSON_DOCUMENT)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="payment_events_provider_event_key"),
    )
