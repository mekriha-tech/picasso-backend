"""A buyer's request for an overseas shipping quote, and the owner's answer (issue #102).

    requested --owner quotes--> quoted --payment captured--> paid
        |                         |
        +--> declined <-----------+--> expired   (7 days after quoting)
        +--> closed   <-----------+--> closed    (artwork sold or withdrawn)
        +--> cancelled <----------+              (the buyer, while no order awaits payment)
A request nobody answers expires after 14 days.

`requested` and `quoted` are the open states. The amounts are written once, when the owner
quotes, and never change. A quote does not reserve the artwork: the order made from it does.
"""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base
from app.models.order import JSON_DOCUMENT

STATUS_REQUESTED = "requested"
STATUS_QUOTED = "quoted"
STATUS_DECLINED = "declined"
STATUS_EXPIRED = "expired"
STATUS_CLOSED = "closed"
STATUS_PAID = "paid"
STATUS_CANCELLED = "cancelled"  # by the buyer
QUOTE_STATUSES = (
    STATUS_REQUESTED, STATUS_QUOTED, STATUS_DECLINED, STATUS_EXPIRED, STATUS_CLOSED, STATUS_PAID,
    STATUS_CANCELLED,
)
OPEN_QUOTE_STATUSES = (STATUS_REQUESTED, STATUS_QUOTED)
_OPEN_SQL = text("status IN ('requested','quoted')")


class ShippingQuote(Base):
    __tablename__ = "shipping_quotes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    buyer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    artwork_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artworks.id", ondelete="RESTRICT"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default=STATUS_REQUESTED, server_default=STATUS_REQUESTED
    )
    shipping_name: Mapped[str] = mapped_column(Text, nullable=False)
    shipping_phone: Mapped[str] = mapped_column(Text, nullable=False)
    # {line1, line2, city, state, postal_code, country}
    shipping_address: Mapped[dict] = mapped_column(JSON_DOCUMENT, nullable=False)
    country: Mapped[str] = mapped_column(Text, nullable=False)  # ISO 3166-1 alpha-2, never IN
    # Fixed when quoted, in INR.
    artwork_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    shipping_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    owner_note: Mapped[str | None] = mapped_column(Text)
    decline_reason: Mapped[str | None] = mapped_column(Text)
    quoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quoted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # When the buyer ticked that import duties and local taxes are theirs to pay.
    duties_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set in Python: now() is the transaction's start time on Postgres.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc), server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('requested','quoted','declined','expired','closed','paid','cancelled')",
            name="shipping_quote_status",
        ),
        CheckConstraint("length(country) = 2 AND country <> 'IN'", name="shipping_quote_overseas"),
        CheckConstraint(
            "status NOT IN ('quoted','paid') OR (artwork_price IS NOT NULL "
            "AND shipping_amount IS NOT NULL AND expires_at IS NOT NULL)",
            name="shipping_quote_has_amounts",
        ),
        CheckConstraint(
            "(artwork_price IS NULL OR artwork_price > 0) "
            "AND (shipping_amount IS NULL OR shipping_amount > 0)",
            name="shipping_quote_amounts_positive",
        ),
        Index(
            "one_open_quote_per_buyer_artwork", "buyer_id", "artwork_id", unique=True,
            postgresql_where=_OPEN_SQL,
        ),
        Index("shipping_quotes_buyer_idx", "buyer_id", text("created_at DESC")),
        Index("shipping_quotes_open_artwork_idx", "artwork_id", postgresql_where=_OPEN_SQL),
        Index("shipping_quotes_status_idx", "status", "created_at"),
    )
