"""In-app notifications (issue #88).

`notify()` is the ONE function that creates a notification. It adds the row to the caller's
session and never commits, so a notification exists exactly when the event that caused it was
committed. Each event below has one function here holding its wording and link.

Retries: the state checks and row locks around each event already let it happen once; events that
a client or Razorpay may repeat also pass a `dedupe_key`, backed by a unique index.

Delivery channels (email, WhatsApp: issue #90, not built) plug into `DELIVERY_CHANNELS`. A channel
runs inside the event's transaction, so it must only write rows (an outbox or queue entry) and
never call a provider: an outage must not block an approval or an order.
"""
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.notification import Notification
from app.models.order import Order
from app.models.shipping_quote import ShippingQuote
from app.services.pagination import decode_cursor, encode_cursor

DeliveryChannel = Callable[[AsyncSession, Notification], Awaitable[None]]
DELIVERY_CHANNELS: list[DeliveryChannel] = []

INVALID_CURSOR = "Invalid cursor"


class InvalidCursorError(Exception):
    pass


async def notify(
    db: AsyncSession,
    user_id: uuid.UUID,
    kind: str,
    *,
    title: str,
    body: str | None = None,
    link_url: str | None = None,
    dedupe_key: str | None = None,
) -> None:
    """Does NOT commit. With a `dedupe_key` the user already has, does nothing."""
    if dedupe_key is not None:
        existing = await db.execute(
            select(Notification.id).where(
                Notification.user_id == user_id, Notification.dedupe_key == dedupe_key
            ).limit(1)
        )
        if existing.first() is not None:
            return
    notification = Notification(
        user_id=user_id, kind=kind, title=title, body=body, link_url=link_url,
        dedupe_key=dedupe_key,
    )
    db.add(notification)
    await db.flush([notification])  # autoflush is off; a later call must see this key
    for channel in DELIVERY_CHANNELS:
        await channel(db, notification)


# ---- artist applications ----

async def application_approved(db: AsyncSession, application_id: uuid.UUID, user_id: uuid.UUID) -> None:
    await notify(
        db, user_id, "application_approved",
        title="Your artist application was approved",
        body="You can now use your Artist Studio.", link_url="/studio",
        dedupe_key=f"application:{application_id}:approved",
    )


async def application_rejected(
    db: AsyncSession, application_id: uuid.UUID, user_id: uuid.UUID, reason: str
) -> None:
    await notify(
        db, user_id, "application_rejected",
        title="Your artist application was not approved", body=reason,
        link_url="/become-an-artist", dedupe_key=f"application:{application_id}:rejected",
    )


# ---- artwork review (a work can be sent back many times, so no dedupe key) ----

async def _artist_user_id(db: AsyncSession, artist_id: uuid.UUID) -> uuid.UUID:
    return (
        await db.execute(select(ArtistProfile.user_id).where(ArtistProfile.id == artist_id))
    ).scalar_one()


async def artwork_approved(db: AsyncSession, artwork: Artwork) -> None:
    await notify(
        db, await _artist_user_id(db, artwork.artist_id), "artwork_approved",
        title="Your artwork is now live",
        body=f"\u201c{artwork.title}\u201d was approved and published.",
        link_url=f"/studio/artworks/{artwork.id}",
    )


async def artwork_sent_back(db: AsyncSession, artwork: Artwork, note: str | None = None) -> None:
    title = f"\u201c{artwork.title}\u201d"
    await notify(
        db, await _artist_user_id(db, artwork.artist_id), "artwork_sent_back",
        title="Your artwork was sent back",
        body=f"{title} needs changes: {note}" if note else f"{title} was returned to draft.",
        link_url=f"/studio/artworks/{artwork.id}",
    )


# ---- orders ----

async def _order_buyer(
    db: AsyncSession, order: Order, kind: str, title: str, body: str
) -> None:
    await notify(
        db, order.buyer_id, kind, title=title, body=body, link_url=f"/orders/{order.id}",
        dedupe_key=f"order:{order.id}:{kind}",
    )


async def order_paid(db: AsyncSession, order: Order, artwork: Artwork) -> None:
    """Tells the buyer and the artist. The artist's copy says nothing about the buyer."""
    await _order_buyer(
        db, order, "order_paid", "Payment received",
        f"Your order {order.order_number} for \u201c{artwork.title}\u201d is confirmed.",
    )
    await notify(
        db, await _artist_user_id(db, order.artist_id), "artwork_sold",
        title="Your artwork has sold",
        body=(
            f"\u201c{artwork.title}\u201d was sold (order {order.order_number}). "
            "We will handle shipping and your payment."
        ),
        link_url="/studio/orders", dedupe_key=f"order:{order.id}:artwork_sold",
    )


async def order_fulfilled(db: AsyncSession, order: Order, artwork: Artwork) -> None:
    await _order_buyer(
        db, order, "order_fulfilled", "Your order has been shipped",
        f"Order {order.order_number} for \u201c{artwork.title}\u201d is on its way.",
    )


async def order_cancelled(
    db: AsyncSession, order: Order, artwork: Artwork, *, expired: bool = False
) -> None:
    why = " because payment was not completed in time" if expired else ""
    await _order_buyer(
        db, order, "order_cancelled", "Your order was cancelled",
        f"Order {order.order_number} for \u201c{artwork.title}\u201d was cancelled{why}.",
    )


async def order_refunded(db: AsyncSession, order: Order, artwork: Artwork) -> None:
    await _order_buyer(
        db, order, "order_refunded", "Your payment was refunded",
        f"The payment for order {order.order_number} (\u201c{artwork.title}\u201d) "
        "has been refunded.",
    )


# ---- questions ----

async def question_answered(db: AsyncSession, question_id: uuid.UUID, user_id: uuid.UUID) -> None:
    await notify(
        db, user_id, "question_answered",
        title="Your question was answered", body="Open your questions to read the reply.",
        link_url="/questions", dedupe_key=f"question:{question_id}:answered",
    )


# ---- shipping quotes (issue #102) ----

async def _quote_buyer(
    db: AsyncSession, quote: ShippingQuote, kind: str, title: str, body: str
) -> None:
    await notify(
        db, quote.buyer_id, kind, title=title, body=body, link_url="/quotes",
        dedupe_key=f"quote:{quote.id}:{kind}",
    )


async def quote_ready(db: AsyncSession, quote: ShippingQuote, artwork: Artwork) -> None:
    until = f"{quote.expires_at.day} {quote.expires_at:%B %Y}"
    await _quote_buyer(
        db, quote, "shipping_quote_ready", "Your shipping quote is ready",
        f"Shipping for \u201c{artwork.title}\u201d has been quoted. See the total and pay by {until}.",
    )


async def quote_declined(db: AsyncSession, quote: ShippingQuote, artwork: Artwork) -> None:
    await _quote_buyer(
        db, quote, "shipping_quote_declined", "Your shipping quote request was declined",
        f"\u201c{artwork.title}\u201d: {quote.decline_reason}",
    )


async def quote_closed(db: AsyncSession, quote: ShippingQuote, artwork: Artwork) -> None:
    await _quote_buyer(
        db, quote, "shipping_quote_closed", "Your shipping quote was closed",
        f"\u201c{artwork.title}\u201d is no longer available, so your quote was closed.",
    )


async def quote_expired(db: AsyncSession, quote: ShippingQuote, artwork: Artwork) -> None:
    """An unanswered request lapsed (a sent quote that lapses sends nothing)."""
    await _quote_buyer(
        db, quote, "shipping_quote_expired", "Your shipping quote request expired",
        f"We could not quote shipping for \u201c{artwork.title}\u201d in time. "
        "You can request a new quote.",
    )


# ---- admin messages (issue #100) ----

async def admin_message(
    db: AsyncSession, message_id: uuid.UUID, user_id: uuid.UUID, *, title: str, body: str,
    link_url: str | None,
) -> None:
    """The admin writes the wording; app.services.admin_messages picks the recipients."""
    await notify(
        db, user_id, "admin_message", title=title, body=body, link_url=link_url,
        dedupe_key=f"admin_message:{message_id}",
    )


# ---- reading ----

def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite (tests) hands back naive datetimes; Postgres aware ones. Everything is UTC."""
    if value is None or value.tzinfo:
        return value
    return value.replace(tzinfo=timezone.utc)


def _view(n: Notification) -> dict:
    return {
        "id": n.id, "kind": n.kind, "title": n.title, "body": n.body, "link_url": n.link_url,
        "read_at": _as_utc(n.read_at), "created_at": _as_utc(n.created_at),
    }


async def list_for_user(
    db: AsyncSession, user_id: uuid.UUID, *, limit: int, cursor: str | None
) -> tuple[list[dict], str | None, int]:
    """(items, next_cursor, unread_count), newest first."""
    query = select(Notification).where(Notification.user_id == user_id)
    if cursor:
        decoded = decode_cursor(cursor)
        try:
            created_at = datetime.fromisoformat(decoded[0])
        except (TypeError, ValueError):
            raise InvalidCursorError
        query = query.where(or_(
            Notification.created_at < created_at,
            and_(Notification.created_at == created_at, Notification.id < decoded[1]),
        ))
    rows = list((await db.execute(
        query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit + 1)
    )).scalars())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
    unread = (await db.execute(
        select(func.count()).select_from(Notification).where(
            Notification.user_id == user_id, Notification.read_at.is_(None)
        )
    )).scalar_one()
    return [_view(n) for n in rows], next_cursor, unread


async def mark_read(db: AsyncSession, user_id: uuid.UUID, ids: list[uuid.UUID] | None) -> None:
    """The caller's unread rows only; `ids=None` means all of them. Commits."""
    query = update(Notification).where(
        Notification.user_id == user_id, Notification.read_at.is_(None)
    )
    if ids is not None:
        query = query.where(Notification.id.in_(ids))
    await db.execute(query.values(read_at=datetime.now(timezone.utc)))
    await db.commit()
