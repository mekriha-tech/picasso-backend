"""Fixed-price checkout and the order state machine (PRD rules 18, 19, 20; issue #72).

    pending_payment --paid--------> paid --fulfil--> fulfilled
          |                          |
          +--expiry / admin cancel-> cancelled      paid / fulfilled --refund.processed--> refunded

Locking: every change to an order takes the ARTWORK row first (SELECT ... FOR UPDATE), then the
order row, so two paths never wait on each other in opposite orders. The partial unique index
`one_live_order_per_artwork` is the safety net behind that lock.

The outbound Razorpay call is never made while a transaction is open. Purchase is short
transactions: (1) reserve + create the order, (2) after the call, attach the provider order id or
(3) on failure release the reservation. If the process dies between them the order simply
expires after PAYMENT_WINDOW and the expiry job returns the artwork to `published`, so the worst
case is a reservation that lasts 30 minutes.

Session note: `Session.rollback()` expires every loaded object even with expire_on_commit=False,
and an expired object cannot be read in async code. So where nothing needs discarding these
functions end the transaction with `commit()`, and `rollback()` is used only right before raising.

Functions say in their docstring whether they commit.
"""
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.order import (
    LIVE_ORDER_STATUSES, Order, OrderSource, OrderStatus, Payment, PaymentStatus,
)
from app.models.user import User
from app.services import artworks as artworks_service
from app.services import notifications as notifications_service
from app.services import quote_state
from app.services.pagination import decode_cursor, encode_cursor
from app.services.payment_provider import (
    CURRENCY, PROVIDER_NAME, PaymentProvider, ProviderRejectedError, ProviderUnavailableError,
    to_paise,
)

log = logging.getLogger("app.payments")

# Rule 19: how long a reserved artwork waits for payment.
PAYMENT_WINDOW = timedelta(minutes=30)

# Fixed user-facing copy (PRD 4.1 block).
UNAVAILABLE = "This artwork is no longer available"
OWN_ARTWORK = "You can't buy your own artwork"
NOT_FOR_SALE = "This artwork is not for sale at a fixed price"
PAYMENTS_UNAVAILABLE = "Payments are not available yet"
PROVIDER_DOWN = "Payments are temporarily unavailable. Please try again in a moment."
PROVIDER_REFUSED = "The payment could not be started. Please try again."
ARTWORK_NOT_FOUND = "Artwork not found"
ORDER_NOT_FOUND = "Order not found"
PAYMENT_MISMATCH = "The payment details do not match this order"
SIGNATURE_INVALID = "Payment verification failed"
PAYMENT_NOT_COMPLETED = "The payment was not completed"
EXPIRED_PAID = (
    "Your payment was received, but this order had expired and the artwork is no longer "
    "available. We will refund you."
)
NOT_CANCELLABLE = "Only an order awaiting payment can be cancelled"
NOT_FULFILLABLE = "Only a paid order can be marked fulfilled"
PENDING_OVERSEAS = (
    "You have an overseas order for this artwork awaiting payment. Complete it from your "
    "shipping quotes, or wait for it to expire."
)
INVALID_CURSOR = "Invalid cursor"


class OrderError(Exception):
    """A refusal with the HTTP status and user-facing copy the route should answer with."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """SQLite (tests) hands back naive datetimes; Postgres aware ones. Everything is UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class ShippingDetails:
    name: str
    phone: str
    address: dict  # line1, line2?, city, state, pincode, country


@dataclass(frozen=True)
class PurchaseResult:
    order: Order
    payment: Payment
    artwork: Artwork
    created: bool


# ---- locking ----

async def _lock_artwork(db: AsyncSession, artwork_id: uuid.UUID) -> Artwork | None:
    return (
        await db.execute(
            select(Artwork).where(Artwork.id == artwork_id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


async def lock_order_graph(
    db: AsyncSession, order_id: uuid.UUID
) -> tuple[Artwork, Order, Payment | None] | None:
    """Artwork, then order (both FOR UPDATE and freshly read), then its payment row."""
    artwork_id = (
        await db.execute(select(Order.artwork_id).where(Order.id == order_id))
    ).scalar_one_or_none()
    if artwork_id is None:
        return None
    artwork = await _lock_artwork(db, artwork_id)
    order = (
        await db.execute(
            select(Order).where(Order.id == order_id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    payment = (
        await db.execute(
            select(Payment).where(Payment.order_id == order_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    return artwork, order, payment


# ---- state changes (caller holds the locks, caller commits) ----

def release_artwork(artwork: Artwork) -> None:
    """Rule 19: back to `published`. Only if it is still the reservation we made; an admin who
    has since moved the work elsewhere is not overridden."""
    if artwork.status == ArtworkStatus.reserved:
        artworks_service.apply_status(artwork, ArtworkStatus.published)


def _cancel(order: Order, artwork: Artwork) -> None:
    order.status = OrderStatus.cancelled
    release_artwork(artwork)


def mark_paid(order: Order, artwork: Artwork, now: datetime) -> None:
    """The one place an order becomes paid: rule 20 with the amount actually charged for the
    work (shipping is not part of the sale price)."""
    order.status = OrderStatus.paid
    order.paid_at = now
    artworks_service.apply_status(artwork, ArtworkStatus.sold, sold_price=artwork_amount(order))


def artwork_amount(order: Order) -> Decimal:
    """The price of the work within the total charged."""
    return Decimal(order.amount) - Decimal(order.shipping_amount)


async def has_other_live_order(db: AsyncSession, artwork_id: uuid.UUID, order_id: uuid.UUID) -> bool:
    return (
        await db.execute(
            select(Order.id).where(
                Order.artwork_id == artwork_id, Order.id != order_id,
                Order.status.in_(LIVE_ORDER_STATUSES),
            ).limit(1)
        )
    ).first() is not None


# ---- expiry (rule 19) ----

def _is_due(order: Order, now: datetime) -> bool:
    return (
        order.status == OrderStatus.pending_payment
        and order.payment_due_at is not None
        and as_utc(order.payment_due_at) <= now
    )


async def expire_order(db: AsyncSession, order_id: uuid.UUID, now: datetime | None = None) -> bool:
    """Cancel one unpaid order whose window has passed and free its artwork. Rechecks under the
    locks, so it is safe to run twice or beside a payment. Commits. True if it cancelled."""
    now = now or utcnow()
    graph = await lock_order_graph(db, order_id)
    if graph is None:
        return False
    artwork, order, _ = graph
    if not _is_due(order, now):
        await db.commit()  # nothing to change; release the locks
        return False
    _cancel(order, artwork)
    await notifications_service.order_cancelled(db, order, artwork, expired=True)
    await db.commit()
    log.info("order %s expired unpaid; artwork released", order.order_number)
    return True


async def _expire_due_where(
    db: AsyncSession, *conditions, now: datetime | None = None, limit: int = 200
) -> int:
    now = now or utcnow()
    ids = (
        await db.execute(
            select(Order.id).where(
                Order.status == OrderStatus.pending_payment, Order.payment_due_at <= now,
                *conditions,
            ).order_by(Order.payment_due_at).limit(limit)
        )
    ).scalars().all()
    await db.commit()  # end the read's transaction; each expiry takes its own locks
    count = 0
    for order_id in ids:
        count += await expire_order(db, order_id, now)
    return count


async def expire_unpaid_orders(db: AsyncSession, now: datetime | None = None) -> int:
    """The `expire_unpaid_orders` job body (PRD 4.9). Commits per order."""
    return await _expire_due_where(db, now=now)


async def expire_due_for_artwork(db: AsyncSession, artwork_id: uuid.UUID, now: datetime | None = None) -> int:
    """Lazy expiry when an artwork is read. Commits."""
    return await _expire_due_where(db, Order.artwork_id == artwork_id, now=now)


async def expire_due_for_buyer(db: AsyncSession, buyer_id: uuid.UUID, now: datetime | None = None) -> int:
    """Lazy expiry when a buyer reads their orders. Commits."""
    return await _expire_due_where(db, Order.buyer_id == buyer_id, now=now)


async def pending_order_id_for(db: AsyncSession, buyer_id: uuid.UUID, artwork_id: uuid.UUID) -> uuid.UUID | None:
    """The buyer's own live pending order for this artwork, if any."""
    return (
        await db.execute(
            select(Order.id).where(
                Order.artwork_id == artwork_id, Order.buyer_id == buyer_id,
                Order.status == OrderStatus.pending_payment,
            )
        )
    ).scalar_one_or_none()


# ---- purchase ----

def _new_order_number(now: datetime) -> str:
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L
    return f"CNV-{now.year}-" + "".join(secrets.choice(alphabet) for _ in range(8))


async def _unique_order_number(db: AsyncSession, now: datetime) -> str:
    for _ in range(5):
        number = _new_order_number(now)
        if (await db.execute(select(Order.id).where(Order.order_number == number))).first() is None:
            return number
    raise RuntimeError("could not allocate an order number")


async def _owns_artwork(db: AsyncSession, user: User, artwork: Artwork) -> bool:
    owner = (
        await db.execute(select(ArtistProfile.user_id).where(ArtistProfile.id == artwork.artist_id))
    ).scalar_one_or_none()
    return owner == user.id


async def _artist_is_active(db: AsyncSession, artwork: Artwork) -> bool:
    """A deactivated artist's works are hidden everywhere and must not be sold by id either."""
    return (
        await db.execute(
            select(User.is_active).join(ArtistProfile, ArtistProfile.user_id == User.id)
            .where(ArtistProfile.id == artwork.artist_id)
        )
    ).scalar_one_or_none() is True


async def cancel_stale_orders(db: AsyncSession, artwork: Artwork, now: datetime) -> None:
    """Lazy expiry (rule 19) while the artwork is locked, so a stale reservation never blocks a
    sale. The caller commits."""
    stale = (
        await db.execute(
            select(Order).where(
                Order.artwork_id == artwork.id, Order.status == OrderStatus.pending_payment,
                Order.payment_due_at <= now,
            ).with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().all()
    for order in stale:
        _cancel(order, artwork)
        await notifications_service.order_cancelled(db, order, artwork, expired=True)
    await db.flush()  # autoflush is off; the next query must see the cancellations


async def pending_order_of(db: AsyncSession, buyer_id: uuid.UUID, artwork_id: uuid.UUID) -> Order | None:
    """The buyer's unpaid order for this artwork, locked. The caller holds the artwork lock."""
    return (
        await db.execute(
            select(Order).where(
                Order.artwork_id == artwork_id, Order.buyer_id == buyer_id,
                Order.status == OrderStatus.pending_payment,
            ).with_for_update().execution_options(populate_existing=True)
        )
    ).scalars().first()


async def resume_order(db: AsyncSession, order: Order, artwork: Artwork) -> PurchaseResult:
    """The same order and payment again. Commits."""
    payment = (await db.execute(select(Payment).where(Payment.order_id == order.id))).scalars().one()
    await db.commit()
    return PurchaseResult(order, payment, artwork, created=False)


async def reserve_new_order(
    db: AsyncSession, *, buyer_id: uuid.UUID, artwork: Artwork, amount: Decimal,
    details: ShippingDetails, now: datetime, shipping_amount: Decimal = Decimal("0"),
    quote_id: uuid.UUID | None = None,
) -> PurchaseResult:
    """Create the pending order and reserve the artwork. The caller holds the artwork lock and has
    decided the server-side `amount` (the total to charge). Commits."""
    to_paise(amount)  # refuse a price we cannot charge before reserving anything
    order = Order(
        order_number=await _unique_order_number(db, now),
        buyer_id=buyer_id, artwork_id=artwork.id, artist_id=artwork.artist_id,
        source=OrderSource.direct, status=OrderStatus.pending_payment, amount=amount,
        shipping_amount=shipping_amount, shipping_country=details.address["country"],
        quote_id=quote_id, payment_due_at=now + PAYMENT_WINDOW,
    )
    _apply_shipping(order, details)
    payment = Payment(provider=PROVIDER_NAME, status=PaymentStatus.created, amount=amount)
    try:
        db.add(order)
        await db.flush()
        payment.order_id = order.id
        db.add(payment)
        artworks_service.apply_status(artwork, ArtworkStatus.reserved)
        await db.commit()
    except IntegrityError:
        # one_live_order_per_artwork: someone else holds a live order.
        await db.rollback()
        raise OrderError(409, UNAVAILABLE)
    return PurchaseResult(order, payment, artwork, created=True)


def _apply_shipping(order: Order, details: ShippingDetails) -> None:
    order.shipping_name = details.name
    order.shipping_phone = details.phone
    order.shipping_address = dict(details.address)


async def _reserve_and_create(
    db: AsyncSession, user: User, artwork_id: uuid.UUID, details: ShippingDetails, now: datetime
) -> PurchaseResult:
    """Transaction 1. Commits. Idempotent: the buyer's own pending order is returned again."""
    artwork = await _lock_artwork(db, artwork_id)
    if (
        artwork is None
        or artwork.deleted_at is not None
        or artwork.status not in (ArtworkStatus.published, ArtworkStatus.reserved, ArtworkStatus.sold)
        or not await _artist_is_active(db, artwork)  # also refuses resuming a pending order
    ):
        # Drafts, unlisted, removed and deactivated artists' works are not public; do not reveal
        # they exist.
        await db.commit()
        raise OrderError(404, ARTWORK_NOT_FOUND)
    if await _owns_artwork(db, user, artwork):
        await db.commit()
        raise OrderError(403, OWN_ARTWORK)

    await cancel_stale_orders(db, artwork, now)

    mine = await pending_order_of(db, user.id, artwork.id)
    if mine is not None:
        if mine.quote_id is not None:
            # Its address was priced; a domestic address must not replace it.
            await db.commit()
            raise OrderError(409, PENDING_OVERSEAS)
        _apply_shipping(mine, details)
        return await resume_order(db, mine, artwork)

    if artwork.status != ArtworkStatus.published:
        await db.commit()  # keeps any lazy expiry above
        raise OrderError(409, UNAVAILABLE)
    if artwork.listing_type != ListingType.sale or artwork.price is None:
        await db.commit()
        raise OrderError(409, NOT_FOR_SALE)

    return await reserve_new_order(
        db, buyer_id=user.id, artwork=artwork, amount=Decimal(artwork.price),
        details=details, now=now,
    )


async def _attach_provider_order(db: AsyncSession, order_id: uuid.UUID, provider_order_id: str) -> str:
    """Transaction 2. Records the Razorpay order id unless a concurrent request of the same buyer
    already did (then theirs wins and is returned, so both callers see one id). Commits."""
    graph = await lock_order_graph(db, order_id)
    if graph is None:
        await db.rollback()
        raise OrderError(409, UNAVAILABLE)
    _, order, payment = graph
    if order.status != OrderStatus.pending_payment or payment is None:
        await db.rollback()
        raise OrderError(409, UNAVAILABLE)
    if payment.provider_ref is None:
        payment.provider_ref = provider_order_id
    ref = payment.provider_ref
    await db.commit()
    return ref


async def _abandon_checkout(db: AsyncSession, order_id: uuid.UUID) -> None:
    """Transaction 3, after a failed provider call: cancel the just-created order and release the
    artwork, unless another request has since attached a provider order. Never raises: if the
    database is also failing, the expiry job cleans up."""
    try:
        graph = await lock_order_graph(db, order_id)
        if graph is not None:
            artwork, order, payment = graph
            if order.status == OrderStatus.pending_payment and payment and payment.provider_ref is None:
                _cancel(order, artwork)
        await db.commit()
    except Exception:
        log.exception("could not release the reservation for order %s; expiry will", order_id)
        try:
            await db.rollback()
        except Exception:
            pass


@dataclass(frozen=True)
class CheckoutSession:
    """What the frontend needs to open Razorpay Checkout."""
    key_id: str
    order_id: str
    amount: int  # paise
    currency: str


async def purchase_artwork(
    db: AsyncSession,
    *,
    user: User,
    artwork_id: uuid.UUID,
    details: ShippingDetails,
    provider: PaymentProvider,
    now: datetime | None = None,
) -> tuple[PurchaseResult, CheckoutSession]:
    """POST /artworks/{id}/purchase. Commits (several short transactions, see the module doc)."""
    now = now or utcnow()
    result = await _reserve_and_create(db, user, artwork_id, details, now)
    return result, await open_checkout(db, result, provider)


async def open_checkout(
    db: AsyncSession, result: PurchaseResult, provider: PaymentProvider
) -> CheckoutSession:
    """Make sure the order has a Razorpay order for its stored total. A failure releases the
    reservation. Commits."""
    order, payment = result.order, result.payment
    paise = to_paise(order.amount)
    number, order_id = order.order_number, order.id  # a failed cleanup may roll back and expire `order`

    provider_order_id = payment.provider_ref
    if provider_order_id is None:
        try:
            created = await provider.create_order(
                amount_paise=paise, receipt=number,
                notes={"order_id": str(order_id), "order_number": number},
            )
            if created.amount != paise or created.currency != CURRENCY:
                raise ProviderRejectedError("provider order does not match the request")
        except ProviderUnavailableError:
            await _abandon_checkout(db, order_id)
            log.warning("razorpay unavailable creating order for %s", number)
            raise OrderError(503, PROVIDER_DOWN)
        except ProviderRejectedError:
            await _abandon_checkout(db, order_id)
            log.warning("razorpay refused order creation for %s", number)
            raise OrderError(502, PROVIDER_REFUSED)
        provider_order_id = await _attach_provider_order(db, order_id, created.id)
    return CheckoutSession(provider.key_id, provider_order_id, paise, CURRENCY)


# ---- paying ----

@dataclass(frozen=True)
class SettleResult:
    outcome: str
    order: Order | None = None


async def _find_graph_by_provider_order(db: AsyncSession, provider_order_id: str):
    order_id = (
        await db.execute(
            select(Payment.order_id).where(
                Payment.provider == PROVIDER_NAME, Payment.provider_ref == provider_order_id
            )
        )
    ).scalar_one_or_none()
    return await lock_order_graph(db, order_id) if order_id else None


async def settle_captured_payment(
    db: AsyncSession,
    *,
    provider_order_id: str,
    provider_payment_id: str,
    amount_paise: int,
    currency: str,
    summary: dict,
    now: datetime | None = None,
) -> SettleResult:
    """A captured payment, from /pay or the webhook (same rules for both). Does NOT commit, so
    the webhook can record its event in the same transaction.

    A capture on a still-pending order is recorded as paid even if the artist has since been
    deactivated: the buyer paid within the window, and the owner decides whether to refund.

    Outcomes: paid, already_paid, revived (late payment, artwork still free), needs_refund (late
    payment, artwork gone or artist deactivated: order stays cancelled, payment stays captured),
    anomaly_amount_mismatch (nothing changes), anomaly_duplicate_capture (a second payment for an order that already has
    one: needs a refund), ignored_refunded, unknown_order.
    """
    now = now or utcnow()
    graph = await _find_graph_by_provider_order(db, provider_order_id)
    if graph is None:
        return SettleResult("unknown_order")
    artwork, order, payment = graph

    if amount_paise != to_paise(order.amount) or currency != CURRENCY:
        return SettleResult("anomaly_amount_mismatch", order)
    if payment.status == PaymentStatus.refunded:
        return SettleResult("ignored_refunded", order)
    if payment.provider_payment_id not in (None, provider_payment_id):
        return SettleResult("anomaly_duplicate_capture", order)

    payment.provider_payment_id = provider_payment_id
    payment.status = PaymentStatus.captured
    payment.raw_payload = summary

    if order.status == OrderStatus.pending_payment:
        mark_paid(order, artwork, now)
        await quote_state.sold(db, order, artwork)
        await notifications_service.order_paid(db, order, artwork)
        return SettleResult("paid", order)
    if order.status in (OrderStatus.paid, OrderStatus.fulfilled):
        return SettleResult("already_paid", order)
    if order.status == OrderStatus.cancelled:
        # Money arrived after the window closed. Revive only if the work is still on sale (which
        # includes the artist being active) and nobody else holds an order for it; otherwise the
        # captured payment on a cancelled order is the "paid, needs refund" flag (see orders_needing_refund).
        if (
            artwork.deleted_at is None
            and artwork.status == ArtworkStatus.published
            and artwork.listing_type == ListingType.sale
            and await _artist_is_active(db, artwork)
            and not await has_other_live_order(db, artwork.id, order.id)
            # The owner has since declined the quote this order was paying.
            and not (order.quote_id and await quote_state.withdrawn_by_owner(db, order.quote_id))
        ):
            mark_paid(order, artwork, now)
            await quote_state.sold(db, order, artwork)
            await notifications_service.order_paid(db, order, artwork)
            return SettleResult("revived", order)
        return SettleResult("needs_refund", order)
    return SettleResult("ignored_refunded", order)  # a refunded order


async def record_failed_payment(db: AsyncSession, provider_order_id: str) -> SettleResult:
    """payment.failed: noted on the payment row; the order stays pending until it expires (the
    buyer may retry on the same Razorpay order). A later capture overrides it. No commit."""
    graph = await _find_graph_by_provider_order(db, provider_order_id)
    if graph is None:
        return SettleResult("unknown_order")
    _, order, payment = graph
    if payment.status in (PaymentStatus.created, PaymentStatus.authorized):
        payment.status = PaymentStatus.failed
    return SettleResult("failed_recorded", order)


async def apply_refund(
    db: AsyncSession, *, provider_payment_id: str, refund_paise: int | None
) -> SettleResult:
    """refund.processed. A full refund marks the order `refunded` (and the payment); the artwork
    is NOT republished, the admin decides. A partial refund changes nothing. No commit."""
    order_id = (
        await db.execute(
            select(Payment.order_id).where(
                Payment.provider == PROVIDER_NAME, Payment.provider_payment_id == provider_payment_id
            )
        )
    ).scalar_one_or_none()
    graph = await lock_order_graph(db, order_id) if order_id else None
    if graph is None:
        return SettleResult("anomaly_unknown_refund")
    artwork, order, payment = graph
    if refund_paise is None or refund_paise != to_paise(order.amount):
        return SettleResult("partial_refund_ignored", order)
    newly_refunded = payment.status != PaymentStatus.refunded
    payment.status = PaymentStatus.refunded
    if order.status in (OrderStatus.paid, OrderStatus.fulfilled):
        order.status = OrderStatus.refunded
    if newly_refunded:
        await notifications_service.order_refunded(db, order, artwork)
    return SettleResult("refunded", order)


async def confirm_payment(
    db: AsyncSession,
    *,
    user: User,
    order_id: uuid.UUID,
    razorpay_payment_id: str,
    razorpay_order_id: str,
    razorpay_signature: str,
    provider: PaymentProvider,
) -> tuple[Order, bool]:
    """POST /orders/{id}/pay. Returns (order, settled). settled=False means Razorpay could not be
    asked (or has not captured yet) and the order is still pending; the webhook finishes it.
    The client's signature only proves the payment belongs to our Razorpay order; the order is
    marked paid only after the payment is fetched from Razorpay and its status, amount, currency
    and order id are confirmed. Commits."""
    order = (
        await db.execute(select(Order).where(Order.id == order_id, Order.buyer_id == user.id))
    ).scalars().first()
    if order is None:
        raise OrderError(404, ORDER_NOT_FOUND)
    number = order.order_number  # read now: a rollback below would expire the object
    payment = (await db.execute(select(Payment).where(Payment.order_id == order.id))).scalars().one()
    if payment.provider_ref is None or razorpay_order_id != payment.provider_ref:
        raise OrderError(400, PAYMENT_MISMATCH)
    if not provider.verify_checkout_signature(
        order_id=razorpay_order_id, payment_id=razorpay_payment_id, signature=razorpay_signature
    ):
        log.warning("bad checkout signature for order %s", number)
        raise OrderError(400, SIGNATURE_INVALID)
    if order.status in (OrderStatus.paid, OrderStatus.fulfilled):
        return order, True

    try:
        fetched = await provider.fetch_payment(razorpay_payment_id)
    except ProviderUnavailableError:
        log.warning("razorpay unreachable confirming order %s; leaving it to the webhook", number)
        return order, False
    except ProviderRejectedError:
        raise OrderError(400, PAYMENT_MISMATCH)
    if fetched.order_id != razorpay_order_id:
        raise OrderError(400, PAYMENT_MISMATCH)
    if fetched.status == "authorized":
        # Not captured yet (account not on automatic capture, or still in flight): wait.
        log.warning("payment for order %s is authorized, not captured", number)
        return order, False
    if fetched.status != "captured":
        raise OrderError(400, PAYMENT_NOT_COMPLETED)

    result = await settle_captured_payment(
        db, provider_order_id=razorpay_order_id, provider_payment_id=razorpay_payment_id,
        amount_paise=fetched.amount, currency=fetched.currency,
        summary={"id": fetched.id, "order_id": fetched.order_id, "status": fetched.status,
                 "amount": fetched.amount, "currency": fetched.currency},
    )
    if result.outcome.startswith("anomaly_"):
        await db.rollback()
        log.error("payment %s on order %s: %s", fetched.id, number, result.outcome)
        raise OrderError(400, PAYMENT_MISMATCH)
    if result.outcome == "needs_refund":
        await db.commit()  # keep the captured payment recorded
        raise OrderError(409, EXPIRED_PAID)
    await db.commit()
    return result.order or order, True


# ---- admin-facing state changes (PR B wraps these in the panel and audit logs them) ----

ACTION_ORDER_CANCELLED = "order_cancelled"
ACTION_ORDER_FULFILLED = "order_fulfilled"


async def cancel_pending_order(
    db: AsyncSession, order_id: uuid.UUID, actor: User | None = None
) -> Order:
    """Cancel an order awaiting payment and release the artwork. With an `actor` (the admin
    panel) an audit row is written in the same transaction. Commits."""
    graph = await lock_order_graph(db, order_id)
    if graph is None:
        raise OrderError(404, ORDER_NOT_FOUND)
    artwork, order, _ = graph
    if order.status != OrderStatus.pending_payment:
        await db.rollback()
        raise OrderError(409, NOT_CANCELLABLE)
    _cancel(order, artwork)
    if actor is not None:
        await artworks_service.add_audit(db, actor, artwork, ACTION_ORDER_CANCELLED)
    await notifications_service.order_cancelled(db, order, artwork)
    await db.commit()
    return order


async def fulfil_order(
    db: AsyncSession, order_id: uuid.UUID, now: datetime | None = None, actor: User | None = None
) -> Order:
    """paid -> fulfilled. With an `actor` an audit row is written in the same transaction.
    Commits."""
    graph = await lock_order_graph(db, order_id)
    if graph is None:
        raise OrderError(404, ORDER_NOT_FOUND)
    artwork, order, _ = graph
    if order.status != OrderStatus.paid:
        await db.rollback()
        raise OrderError(409, NOT_FULFILLABLE)
    order.status = OrderStatus.fulfilled
    order.fulfilled_at = now or utcnow()
    if actor is not None:
        await artworks_service.add_audit(db, actor, artwork, ACTION_ORDER_FULFILLED)
    await notifications_service.order_fulfilled(db, order, artwork)
    await db.commit()
    return order


def needs_refund_clause():
    """Orders that were cancelled (expired) but whose payment was captured: the money is with
    Razorpay and must be refunded from its dashboard. Once refunded, `refund.processed` flips the
    payment to `refunded` and the order drops out of this list."""
    return and_(Order.status == OrderStatus.cancelled, Payment.status == PaymentStatus.captured)


async def orders_needing_refund(db: AsyncSession) -> list[tuple[Order, Payment]]:
    rows = await db.execute(
        select(Order, Payment).join(Payment, Payment.order_id == Order.id)
        .where(needs_refund_clause()).order_by(Order.created_at.desc())
    )
    return [(o, p) for o, p in rows.all()]


# ---- reads ----

def money(value: Decimal) -> str:
    return f"{Decimal(value).quantize(Decimal('0.01'))}"


def buyer_view(order: Order, artwork: Artwork, artist_name: str | None, payment: Payment | None) -> dict:
    """Own order for the buyer: includes the shipping details, never provider ids or secrets."""
    return {
        "id": order.id, "order_number": order.order_number, "status": order.status.value,
        "source": order.source.value, "amount": money(order.amount), "currency": CURRENCY,
        "artwork_amount": money(artwork_amount(order)),
        "shipping_amount": money(order.shipping_amount),
        "shipping_country": order.shipping_country, "quote_id": order.quote_id,
        "artwork": {
            "id": artwork.id, "slug": artwork.slug, "title": artwork.title,
            "primary_image_url": artwork.primary_image_url, "artist_name": artist_name,
            "artist": {"display_name": artist_name},
        },
        "shipping_name": order.shipping_name, "shipping_phone": order.shipping_phone,
        # Two fields so that `shipping_address` keeps its documented (Indian) shape.
        "shipping_address": order.shipping_address if order.shipping_country == "IN" else None,
        "overseas_address": order.shipping_address if order.shipping_country != "IN" else None,
        "payment_status": payment.status.value if payment else None,
        "payment_due_at": order.payment_due_at, "paid_at": order.paid_at,
        "fulfilled_at": order.fulfilled_at, "created_at": order.created_at,
    }


def artist_view(order: Order, artwork: Artwork) -> dict:
    """What the artist sees of a sale: nothing about the buyer (the owner ships the work)."""
    return {
        "order_number": order.order_number, "status": order.status.value,
        # The price of the work, without shipping (which would hint at where the buyer is).
        "amount": money(artwork_amount(order)), "currency": CURRENCY,
        "artwork": {
            "id": artwork.id, "slug": artwork.slug, "title": artwork.title,
            "primary_image_url": artwork.primary_image_url,
        },
        "created_at": order.created_at, "paid_at": order.paid_at,
        "fulfilled_at": order.fulfilled_at,
    }


def _buyer_query(user: User):
    return (
        select(Order, Artwork, ArtistProfile.display_name, Payment)
        .join(Artwork, Artwork.id == Order.artwork_id)
        .join(ArtistProfile, ArtistProfile.id == Order.artist_id)
        .outerjoin(Payment, Payment.order_id == Order.id)
        .where(Order.buyer_id == user.id)
    )


async def get_buyer_order(
    db: AsyncSession, user: User, order_id: uuid.UUID, *, lazy_expire: bool = True
) -> dict | None:
    """The buyer's own order, or None (another user's order is indistinguishable from none).
    Lazy expiry commits; the pay flow turns it off so that a payment in flight is never
    cancelled by merely looking at it."""
    if lazy_expire:
        await expire_due_for_buyer(db, user.id)
    row = (await db.execute(_buyer_query(user).where(Order.id == order_id))).first()
    return None if row is None else buyer_view(*row)


def _cursor_filter(cursor: str | None):
    if not cursor:
        return None
    decoded = decode_cursor(cursor)
    if decoded is None:
        raise OrderError(400, INVALID_CURSOR)
    raw, cursor_id = decoded
    try:
        created_at = datetime.fromisoformat(raw)
    except ValueError:
        raise OrderError(400, INVALID_CURSOR)
    return or_(
        Order.created_at < created_at,
        and_(Order.created_at == created_at, Order.id < cursor_id),
    )


def _page(rows: list, limit: int):
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1][0].created_at, rows[-1][0].id)
    return rows, next_cursor


async def list_buyer_orders(
    db: AsyncSession, user: User, *, limit: int = 24, cursor: str | None = None
) -> tuple[list[dict], str | None]:
    await expire_due_for_buyer(db, user.id)
    query = _buyer_query(user)
    clause = _cursor_filter(cursor)
    if clause is not None:
        query = query.where(clause)
    rows = (
        await db.execute(query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit + 1))
    ).all()
    rows, next_cursor = _page(rows, limit)
    return [buyer_view(*row) for row in rows], next_cursor


# Orders an artist sees: completed sales only. Unpaid and cancelled orders are not sales.
ARTIST_VISIBLE_STATUSES = (OrderStatus.paid, OrderStatus.fulfilled, OrderStatus.refunded)


async def list_artist_orders(
    db: AsyncSession, artist_id: uuid.UUID, *, limit: int = 24, cursor: str | None = None
) -> tuple[list[dict], str | None]:
    query = (
        select(Order, Artwork).join(Artwork, Artwork.id == Order.artwork_id)
        .where(Order.artist_id == artist_id, Order.status.in_(ARTIST_VISIBLE_STATUSES))
    )
    clause = _cursor_filter(cursor)
    if clause is not None:
        query = query.where(clause)
    rows = (
        await db.execute(query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit + 1))
    ).all()
    rows, next_cursor = _page(rows, limit)
    return [artist_view(o, a) for o, a in rows], next_cursor


async def checkout_view(db: AsyncSession, result: PurchaseResult) -> dict:
    name = (
        await db.execute(
            select(ArtistProfile.display_name).where(ArtistProfile.id == result.order.artist_id)
        )
    ).scalar_one_or_none()
    return buyer_view(result.order, result.artwork, name, result.payment)
