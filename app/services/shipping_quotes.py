"""Overseas shipping quotes (issue #102): the buyer asks, the owner prices or declines, the buyer
pays through the ordinary checkout.

Money: the artwork price is read from the artwork and the shipping amount from the owner's form,
both under the artwork lock, stored on the quote and never changed. The order total is their sum;
nothing the buyer sends takes part in it.

Lock order: (buyer's user row, for the open-quote limit) -> artwork -> order -> quote.
"""
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.order import Order, OrderStatus
from app.models.shipping_quote import (
    OPEN_QUOTE_STATUSES, QUOTE_STATUSES, STATUS_CANCELLED, STATUS_CLOSED, STATUS_DECLINED, STATUS_EXPIRED,
    STATUS_PAID, STATUS_QUOTED, STATUS_REQUESTED, ShippingQuote,
)
from app.models.user import User
from app.services import notifications as notifications_service
from app.services import orders as orders_service
from app.services import quote_state
from app.services.pagination import decode_cursor, encode_cursor
from app.services.payment_provider import CURRENCY, PaymentProvider

QUOTE_VALIDITY = timedelta(days=7)
OPEN_LIMIT = 5
PAGE_SIZE = 25
# A guard against a typing slip in the admin form, not a business rule.
MAX_SHIPPING = Decimal("1000000.00")
MAX_TOTAL = Decimal("9999999999.99")  # NUMERIC(12,2)
MAX_TEXT = 500
_AMOUNT_RE = re.compile(r"[0-9]{1,9}(\.[0-9]{1,2})?")

# Fixed user-facing copy.
QUOTE_NOT_FOUND = "Quote not found"
ALREADY_OPEN = "You already have an open quote request for this artwork"
TOO_MANY_OPEN = (
    f"You already have {OPEN_LIMIT} open quote requests. Please wait for one to be answered "
    "or to expire before asking for another."
)
NOT_READY = "This quote is not ready yet"
DECLINED = "This quote request was declined"
CLOSED = "This quote was closed because the artwork is no longer available"
EXPIRED = "This quote has expired. Please request a new one."
PAID = "This quote has already been paid"
CANCELLED = "This quote was cancelled"
CANNOT_CANCEL = "This quote can no longer be cancelled"
CANCEL_BEING_PAID = (
    "You have an order for this quote awaiting payment. Complete it or wait for it to expire "
    "before cancelling."
)
BUSY = "Another buyer is paying for this artwork right now. Please try again later."
ACCEPT_DUTIES = "Please accept that import duties and local taxes are yours to pay."
PENDING_OTHER = (
    "You already have an order for this artwork awaiting payment. Complete it or wait for it "
    "to expire."
)
_NOT_PAYABLE = {
    STATUS_REQUESTED: NOT_READY, STATUS_DECLINED: DECLINED, STATUS_CLOSED: CLOSED,
    STATUS_EXPIRED: EXPIRED, STATUS_PAID: PAID, STATUS_CANCELLED: CANCELLED,
}
# Admin panel copy.
ADMIN_NOT_FOUND = "Quote not found."
BAD_AMOUNT = "Enter the shipping cost in rupees, digits only, for example 4500 or 4500.50."
AMOUNT_RANGE = f"The shipping cost must be more than 0 and at most {MAX_SHIPPING}."
NOTE_TOO_LONG = f"The note can be at most {MAX_TEXT} characters."
REASON_REQUIRED = "Write why you are declining; the buyer sees it."
REASON_TOO_LONG = f"The reason can be at most {MAX_TEXT} characters."
NOT_WAITING = "This request is no longer waiting for a quote. Nothing was changed."
NOT_OPEN = "This quote is no longer open. Nothing was changed."
PRICE_CHANGED = (
    "The artwork's price changed since you opened this page. Check the new total and send again."
)
BEING_PAID = (
    "The buyer is paying this quote right now. Cancel the pending order first (Orders)."
)

ACTION_SENT = "shipping_quote_sent"
ACTION_DECLINED = "shipping_quote_declined"

ADMIN_FILTERS = (
    STATUS_REQUESTED, STATUS_QUOTED, STATUS_PAID, STATUS_DECLINED, STATUS_EXPIRED,
    STATUS_CLOSED, STATUS_CANCELLED, "all",
)


class QuoteError(Exception):
    """A refusal with the HTTP status and user-facing copy the route should answer with."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite (tests) hands back naive datetimes; Postgres aware ones. Everything is UTC."""
    if value is None or value.tzinfo:
        return value
    return value.replace(tzinfo=timezone.utc)


def _money(value: Decimal | None) -> str | None:
    return None if value is None else orders_service.money(value)


async def _lock_artwork(db: AsyncSession, artwork_id: uuid.UUID) -> Artwork | None:
    return (
        await db.execute(
            select(Artwork).where(Artwork.id == artwork_id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


async def _lock_quote(db: AsyncSession, quote_id: uuid.UUID) -> ShippingQuote:
    return (
        await db.execute(
            select(ShippingQuote).where(ShippingQuote.id == quote_id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().one()


async def _refuse(db: AsyncSession, status_code: int, detail: str):
    """Keeps what the request found out (expiry, closing) and releases the locks."""
    await db.commit()
    raise QuoteError(status_code, detail)


# ---- reads ----

async def _views(db: AsyncSession, quotes: list[ShippingQuote]) -> list[dict]:
    if not quotes:
        return []
    artworks = {
        artwork.id: (artwork, name)
        for artwork, name in (
            await db.execute(
                select(Artwork, ArtistProfile.display_name)
                .join(ArtistProfile, ArtistProfile.id == Artwork.artist_id)
                .where(Artwork.id.in_([q.artwork_id for q in quotes]))
            )
        ).all()
    }
    # The quote's order, if one is pending or went through. Cancelled ones are not shown.
    orders = dict(
        (
            await db.execute(
                select(Order.quote_id, Order.id)
                .where(
                    Order.quote_id.in_([q.id for q in quotes]),
                    Order.status != OrderStatus.cancelled,
                )
                .order_by(Order.created_at)
            )
        ).all()
    )
    views = []
    for q in quotes:
        artwork, artist_name = artworks[q.artwork_id]
        total = None if q.artwork_price is None else q.artwork_price + q.shipping_amount
        views.append({
            "id": q.id, "status": q.status,
            "artwork": {
                "id": artwork.id, "slug": artwork.slug, "title": artwork.title,
                "primary_image_url": artwork.primary_image_url, "artist_name": artist_name,
                "artist": {"display_name": artist_name},
            },
            "shipping_name": q.shipping_name, "shipping_phone": q.shipping_phone,
            "address": q.shipping_address, "currency": CURRENCY,
            "artwork_price": _money(q.artwork_price), "shipping_amount": _money(q.shipping_amount),
            "total": _money(total), "note": q.owner_note, "decline_reason": q.decline_reason,
            "quoted_at": _as_utc(q.quoted_at), "expires_at": _as_utc(q.expires_at),
            "created_at": _as_utc(q.created_at), "order_id": orders.get(q.id),
        })
    return views


async def list_for_user(
    db: AsyncSession, user_id: uuid.UUID, *, limit: int, cursor: str | None
) -> tuple[list[dict], str | None]:
    """(items, next_cursor), newest first. Commits (lazy expiry and closing)."""
    after = None
    if cursor:
        decoded = decode_cursor(cursor)
        try:
            after = (datetime.fromisoformat(decoded[0]), decoded[1])
        except (TypeError, ValueError):
            raise QuoteError(400, orders_service.INVALID_CURSOR)
    await quote_state.sweep(db, buyer_id=user_id)
    query = select(ShippingQuote).where(ShippingQuote.buyer_id == user_id)
    if after:
        query = query.where(or_(
            ShippingQuote.created_at < after[0],
            and_(ShippingQuote.created_at == after[0], ShippingQuote.id < after[1]),
        ))
    rows = list((await db.execute(
        query.order_by(ShippingQuote.created_at.desc(), ShippingQuote.id.desc()).limit(limit + 1)
    )).scalars())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
    return await _views(db, rows), next_cursor


# ---- the buyer asks ----

async def request_quote(
    db: AsyncSession, *, user_id: uuid.UUID, artwork_id: uuid.UUID, name: str, phone: str,
    address: dict,
) -> tuple[dict, bool]:
    """(quote, created). Sending the same request again returns the open quote. Commits."""
    await quote_state.sweep(db, buyer_id=user_id)
    # Serialise this buyer's requests so count-then-insert cannot overshoot the limit. NO KEY
    # UPDATE does not block the foreign-key checks of their concurrent orders.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    artwork = await _lock_artwork(db, artwork_id)
    if (
        artwork is None
        or artwork.deleted_at is not None
        or artwork.status not in (ArtworkStatus.published, ArtworkStatus.reserved, ArtworkStatus.sold)
        or not (
            await db.execute(
                select(User.is_active).join(ArtistProfile, ArtistProfile.user_id == User.id)
                .where(ArtistProfile.id == artwork.artist_id)
            )
        ).scalar_one_or_none()
    ):
        await _refuse(db, 404, orders_service.ARTWORK_NOT_FOUND)
    owner = (
        await db.execute(select(ArtistProfile.user_id).where(ArtistProfile.id == artwork.artist_id))
    ).scalar_one()
    if owner == user_id:
        await _refuse(db, 403, orders_service.OWN_ARTWORK)

    existing = (
        await db.execute(
            select(ShippingQuote).where(
                ShippingQuote.buyer_id == user_id, ShippingQuote.artwork_id == artwork_id,
                ShippingQuote.status.in_(OPEN_QUOTE_STATUSES),
            )
        )
    ).scalars().first()
    if existing is not None:
        same = (existing.shipping_name, existing.shipping_phone, existing.shipping_address) == (
            name, phone, address
        )
        if not same:
            await _refuse(db, 409, ALREADY_OPEN)
        await db.commit()
        return (await _views(db, [existing]))[0], False

    if artwork.status != ArtworkStatus.published:
        await _refuse(db, 409, orders_service.UNAVAILABLE)
    if artwork.listing_type != ListingType.sale or artwork.price is None:
        await _refuse(db, 409, orders_service.NOT_FOR_SALE)
    open_count = (
        await db.execute(
            select(func.count()).select_from(ShippingQuote).where(
                ShippingQuote.buyer_id == user_id, ShippingQuote.status.in_(OPEN_QUOTE_STATUSES)
            )
        )
    ).scalar_one()
    if open_count >= OPEN_LIMIT:
        await _refuse(db, 409, TOO_MANY_OPEN)

    quote = ShippingQuote(
        buyer_id=user_id, artwork_id=artwork_id, status=STATUS_REQUESTED, shipping_name=name,
        shipping_phone=phone, shipping_address=dict(address), country=address["country"],
    )
    db.add(quote)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise QuoteError(409, ALREADY_OPEN)
    return (await _views(db, [quote]))[0], True


# ---- the buyer cancels ----

async def cancel_quote(db: AsyncSession, *, user_id: uuid.UUID, quote_id: uuid.UUID) -> dict:
    """requested or quoted -> cancelled, by the buyer; frees the open-request slot. Refused while
    an order for the quote awaits payment (that order is left alone). Cancelling again returns the
    cancelled quote. Same lock order as everywhere: buyer, artwork, order, quote. Commits."""
    artwork_id = (
        await db.execute(
            select(ShippingQuote.artwork_id).where(
                ShippingQuote.id == quote_id, ShippingQuote.buyer_id == user_id
            )
        )
    ).scalar_one_or_none()
    if artwork_id is None:
        await _refuse(db, 404, QUOTE_NOT_FOUND)
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    artwork = await _lock_artwork(db, artwork_id)
    await orders_service.cancel_stale_orders(db, artwork, _now())
    await quote_state.refresh_artwork_quotes(db, artwork)
    quote = await _lock_quote(db, quote_id)
    if quote.status == STATUS_CANCELLED:
        await db.commit()
        return (await _views(db, [quote]))[0]
    if quote.status not in OPEN_QUOTE_STATUSES:
        await _refuse(db, 409, CANNOT_CANCEL)
    pending = await db.execute(
        select(Order.id).where(
            Order.quote_id == quote.id, Order.status == OrderStatus.pending_payment
        ).limit(1)
    )
    if pending.first() is not None:
        await _refuse(db, 409, CANCEL_BEING_PAID)
    quote.status = STATUS_CANCELLED
    await db.commit()
    return (await _views(db, [quote]))[0]


# ---- the buyer pays ----

async def order_quote(
    db: AsyncSession, *, user_id: uuid.UUID, quote_id: uuid.UUID, accept_duties: bool,
    provider: PaymentProvider, now: datetime | None = None,
) -> tuple[orders_service.PurchaseResult, orders_service.CheckoutSession]:
    """POST /me/shipping-quotes/{id}/order: the checkout of `purchase_artwork`, with the quoted
    total and the quoted address. Calling it again returns the same pending order. Commits."""
    now = now or _now()
    artwork_id = (
        await db.execute(
            select(ShippingQuote.artwork_id).where(
                ShippingQuote.id == quote_id, ShippingQuote.buyer_id == user_id
            )
        )
    ).scalar_one_or_none()
    if artwork_id is None:
        await _refuse(db, 404, QUOTE_NOT_FOUND)
    if not accept_duties:
        await _refuse(db, 400, ACCEPT_DUTIES)
    await db.commit()

    artwork = await _lock_artwork(db, artwork_id)
    await orders_service.cancel_stale_orders(db, artwork, now)
    await quote_state.refresh_artwork_quotes(db, artwork, now)
    quote = await _lock_quote(db, quote_id)
    if quote.status != STATUS_QUOTED:
        await _refuse(db, 409, _NOT_PAYABLE[quote.status])
    owner = (
        await db.execute(select(ArtistProfile.user_id).where(ArtistProfile.id == artwork.artist_id))
    ).scalar_one()
    if owner == user_id:
        await _refuse(db, 403, orders_service.OWN_ARTWORK)

    mine = await orders_service.pending_order_of(db, user_id, artwork.id)
    if mine is not None:
        if mine.quote_id != quote.id:
            await _refuse(db, 409, PENDING_OTHER)
        result = await orders_service.resume_order(db, mine, artwork)
    else:
        if artwork.status != ArtworkStatus.published:
            await _refuse(db, 409, BUSY)
        quote.duties_accepted_at = now
        try:
            result = await orders_service.reserve_new_order(
                db, buyer_id=user_id, artwork=artwork,
                amount=quote.artwork_price + quote.shipping_amount,
                shipping_amount=quote.shipping_amount, quote_id=quote.id, now=now,
                details=orders_service.ShippingDetails(
                    name=quote.shipping_name, phone=quote.shipping_phone,
                    address=quote.shipping_address,
                ),
            )
        except orders_service.OrderError as exc:
            raise QuoteError(exc.status_code, exc.detail)
    try:
        checkout = await orders_service.open_checkout(db, result, provider)
    except orders_service.OrderError as exc:
        raise QuoteError(exc.status_code, exc.detail)
    return result, checkout


# ---- admin ----

@dataclass
class QuoteRow:
    quote: ShippingQuote
    artwork: Artwork
    artist_name: str
    buyer_name: str
    buyer_email: str
    buyer_phone: str | None
    orders: list


def normalise_filter(value: str | None) -> str:
    return value if value in ADMIN_FILTERS else STATUS_REQUESTED


async def pending_count(db: AsyncSession) -> int:
    """Requests waiting for the owner."""
    return (
        await db.execute(
            select(func.count()).select_from(ShippingQuote)
            .where(ShippingQuote.status == STATUS_REQUESTED)
        )
    ).scalar_one()


def _admin_query():
    return (
        select(
            ShippingQuote, Artwork, ArtistProfile.display_name, User.full_name, User.email,
            User.phone,
        )
        .join(Artwork, Artwork.id == ShippingQuote.artwork_id)
        .join(ArtistProfile, ArtistProfile.id == Artwork.artist_id)
        .join(User, User.id == ShippingQuote.buyer_id)
    )


async def list_quotes(
    db: AsyncSession, *, status: str = STATUS_REQUESTED, page: int = 1
) -> tuple[list[QuoteRow], int, int]:
    """(rows, total, pages). Waiting requests longest first; the others newest first."""
    await quote_state.sweep(db)
    status = normalise_filter(status)
    query = _admin_query()
    count = select(func.count()).select_from(ShippingQuote)
    if status in QUOTE_STATUSES:
        query = query.where(ShippingQuote.status == status)
        count = count.where(ShippingQuote.status == status)
    total = (await db.execute(count)).scalar_one()
    pages = max(math.ceil(total / PAGE_SIZE), 1)
    page = min(max(page, 1), pages)
    order = (
        ShippingQuote.created_at.asc() if status == STATUS_REQUESTED
        else ShippingQuote.created_at.desc()
    )
    raw = (
        await db.execute(
            query.order_by(order, ShippingQuote.id).limit(PAGE_SIZE)
            .offset((page - 1) * PAGE_SIZE)
        )
    ).all()
    return [QuoteRow(*r, orders=[]) for r in raw], total, pages


async def get_detail(db: AsyncSession, quote_id: uuid.UUID) -> QuoteRow | None:
    await quote_state.sweep(db)
    raw = (await db.execute(_admin_query().where(ShippingQuote.id == quote_id))).first()
    if raw is None:
        return None
    orders = (
        await db.execute(
            select(Order).where(Order.quote_id == quote_id).order_by(Order.created_at)
        )
    ).scalars().all()
    return QuoteRow(*raw, orders=list(orders))


def parse_shipping(value: str) -> Decimal:
    value = value.strip()
    if not _AMOUNT_RE.fullmatch(value):
        raise QuoteError(422, BAD_AMOUNT)
    amount = Decimal(value)
    if not 0 < amount <= MAX_SHIPPING:
        raise QuoteError(422, AMOUNT_RANGE)
    return amount


def clean_note(value: str) -> str | None:
    value = value.replace("\r\n", "\n").replace("\x00", "").strip()
    if len(value) > MAX_TEXT:
        raise QuoteError(422, NOTE_TOO_LONG)
    return value or None


async def preview(
    db: AsyncSession, quote_id: uuid.UUID, shipping: str, note: str, seen_price: str
) -> tuple[QuoteRow, Decimal, Decimal, str | None]:
    """What `send_quote` would do, for the confirmation page: (row, shipping, total, note).
    Changes no quote except to close stale ones."""
    amount, note = parse_shipping(shipping), clean_note(note)
    row = await get_detail(db, quote_id)
    if row is None:
        raise QuoteError(404, ADMIN_NOT_FOUND)
    if row.quote.status != STATUS_REQUESTED:
        raise QuoteError(409, NOT_WAITING)
    if seen_price != _money(row.artwork.price):
        raise QuoteError(409, PRICE_CHANGED)
    return row, amount, Decimal(row.artwork.price) + amount, note


async def _lock_for_admin(
    db: AsyncSession, quote_id: uuid.UUID
) -> tuple[Artwork, ShippingQuote]:
    artwork_id = (
        await db.execute(select(ShippingQuote.artwork_id).where(ShippingQuote.id == quote_id))
    ).scalar_one_or_none()
    if artwork_id is None:
        await _refuse(db, 404, ADMIN_NOT_FOUND)
    await db.commit()
    artwork = await _lock_artwork(db, artwork_id)
    await quote_state.refresh_artwork_quotes(db, artwork)
    return artwork, await _lock_quote(db, quote_id)


async def _audit(db: AsyncSession, admin: User, quote: ShippingQuote, action: str) -> None:
    """The target of a quote decision is the buyer."""
    email = (
        await db.execute(select(User.email).where(User.id == quote.buyer_id))
    ).scalar_one()
    db.add(AdminAuditLog(
        actor_id=admin.id, actor_email=str(admin.email), target_user_id=quote.buyer_id,
        target_email=str(email), action=action, artwork_id=quote.artwork_id,
    ))


async def send_quote(
    db: AsyncSession, quote_id: uuid.UUID, admin: User, *, shipping: str, note: str,
    seen_price: str, now: datetime | None = None,
) -> None:
    """requested -> quoted: fixes the artwork's current price and the shipping amount for
    QUOTE_VALIDITY, and tells the buyer. `seen_price` is what the owner saw; a price that has
    changed since is refused. Commits."""
    amount, note = parse_shipping(shipping), clean_note(note)
    admin_id = admin.id
    artwork, quote = await _lock_for_admin(db, quote_id)
    if quote.status != STATUS_REQUESTED:
        await _refuse(db, 409, NOT_WAITING)
    # An open quote survived the refresh, so the work is on sale and has a price.
    if seen_price != _money(artwork.price):
        await _refuse(db, 409, PRICE_CHANGED)
    price = Decimal(artwork.price)
    if price + amount > MAX_TOTAL:
        await _refuse(db, 422, AMOUNT_RANGE)
    now = now or _now()
    quote.status = STATUS_QUOTED
    quote.artwork_price, quote.shipping_amount = price, amount
    quote.owner_note = note
    quote.quoted_at, quote.expires_at = now, now + QUOTE_VALIDITY
    quote.quoted_by = admin_id
    await _audit(db, admin, quote, ACTION_SENT)
    await notifications_service.quote_ready(db, quote, artwork)
    await db.commit()


async def decline(db: AsyncSession, quote_id: uuid.UUID, admin: User, reason: str) -> None:
    """requested or quoted -> declined, with the reason the buyer sees. Refused while an order
    for the quote is awaiting payment. Commits."""
    reason = reason.replace("\r\n", "\n").replace("\x00", "").strip()
    if not reason:
        raise QuoteError(422, REASON_REQUIRED)
    if len(reason) > MAX_TEXT:
        raise QuoteError(422, REASON_TOO_LONG)
    artwork, quote = await _lock_for_admin(db, quote_id)
    if quote.status not in OPEN_QUOTE_STATUSES:
        await _refuse(db, 409, NOT_OPEN)
    pending = await db.execute(
        select(Order.id).where(
            Order.quote_id == quote.id, Order.status == OrderStatus.pending_payment
        ).limit(1)
    )
    if pending.first() is not None:
        await _refuse(db, 409, BEING_PAID)
    quote.status = STATUS_DECLINED
    quote.decline_reason = reason
    await _audit(db, admin, quote, ACTION_DECLINED)
    await notifications_service.quote_declined(db, quote, artwork)
    await db.commit()
