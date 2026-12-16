"""When an open shipping quote stops being open (issue #102).

A leaf module (no import of the orders or artworks services) because both of them call it: a sale
or a withdrawal closes the other buyers' quotes in the same transaction.

Every change to a quote is made while holding its ARTWORK row lock, the same first lock every
order change takes. Paths that change an artwork without calling in here (the admin edit page,
deactivating an account) are caught by `sweep`, which runs on a schedule and before quotes are
read. Nothing relies on the sweep for money: paying a quote rechecks under the lock.
"""
import uuid
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.order import Order, OrderStatus
from app.models.shipping_quote import (
    OPEN_QUOTE_STATUSES, STATUS_CLOSED, STATUS_DECLINED, STATUS_EXPIRED, STATUS_PAID,
    STATUS_QUOTED, STATUS_REQUESTED, ShippingQuote,
)
from app.models.user import User
from app.services import notifications as notifications_service

log = logging.getLogger("app.quotes")

# An unanswered request lapses; a quote the owner sent lasts until its own `expires_at`.
REQUEST_VALIDITY = timedelta(days=14)

# `reserved` is someone's unpaid 30-minute hold, which may lapse; it does not close quotes.
OFFERABLE_STATUSES = (ArtworkStatus.published, ArtworkStatus.reserved)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _artist_is_active(db: AsyncSession, artwork: Artwork) -> bool:
    return (
        await db.execute(
            select(User.is_active).join(ArtistProfile, ArtistProfile.user_id == User.id)
            .where(ArtistProfile.id == artwork.artist_id)
        )
    ).scalar_one_or_none() is True


async def _is_offerable(db: AsyncSession, artwork: Artwork) -> bool:
    return (
        artwork.deleted_at is None
        and artwork.status in OFFERABLE_STATUSES
        and artwork.listing_type == ListingType.sale
        and artwork.price is not None
        and await _artist_is_active(db, artwork)
    )


async def refresh_artwork_quotes(
    db: AsyncSession, artwork: Artwork, now: datetime | None = None
) -> None:
    """Close or expire this artwork's open quotes as needed and tell the buyers of closed ones.
    The caller holds the artwork's row lock and commits."""
    now = now or datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(ShippingQuote, User.is_active)
            .join(User, User.id == ShippingQuote.buyer_id)
            .where(
                ShippingQuote.artwork_id == artwork.id,
                ShippingQuote.status.in_(OPEN_QUOTE_STATUSES),
            )
            .with_for_update(of=ShippingQuote)
            .execution_options(populate_existing=True)
        )
    ).all()
    if not rows:
        return
    offerable = await _is_offerable(db, artwork)
    # A quote whose order is being paid does not expire: the order has its own 30 minutes.
    paying = set(
        (
            await db.execute(
                select(Order.quote_id).where(
                    Order.artwork_id == artwork.id, Order.status == OrderStatus.pending_payment,
                    Order.quote_id.is_not(None),
                )
            )
        ).scalars()
    )
    for quote, buyer_active in rows:
        if not offerable or not buyer_active:
            quote.status = STATUS_CLOSED
            await notifications_service.quote_closed(db, quote, artwork)
        elif (
            quote.status == STATUS_QUOTED and _utc(quote.expires_at) <= now
            and quote.id not in paying
        ):
            quote.status = STATUS_EXPIRED
        elif quote.status == STATUS_REQUESTED and _utc(quote.created_at) + REQUEST_VALIDITY <= now:
            quote.status = STATUS_EXPIRED
            await notifications_service.quote_expired(db, quote, artwork)
    await db.flush()  # autoflush is off; later queries must see the new states


async def sold(db: AsyncSession, order: Order, artwork: Artwork) -> None:
    """An order was just marked paid: its quote (if any) is paid, the others close. The caller
    holds the artwork's row lock and commits."""
    if order.quote_id is not None:
        quote = (
            await db.execute(
                select(ShippingQuote).where(ShippingQuote.id == order.quote_id).with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().one()
        quote.status = STATUS_PAID
        await db.flush([quote])
    await refresh_artwork_quotes(db, artwork)


async def withdrawn_by_owner(db: AsyncSession, quote_id: uuid.UUID) -> bool:
    status = (
        await db.execute(select(ShippingQuote.status).where(ShippingQuote.id == quote_id))
    ).scalar_one_or_none()
    return status == STATUS_DECLINED


async def sweep(
    db: AsyncSession, *, buyer_id: uuid.UUID | None = None, now: datetime | None = None
) -> None:
    """Apply `refresh_artwork_quotes` to every artwork that has a stale open quote (optionally
    only those a given buyer asked about). Commits per artwork."""
    now = now or datetime.now(timezone.utc)
    artist, buyer = aliased(User), aliased(User)
    offerable = and_(
        Artwork.deleted_at.is_(None), Artwork.status.in_(OFFERABLE_STATUSES),
        Artwork.listing_type == ListingType.sale, Artwork.price.is_not(None),
        artist.is_active.is_(True),
    )
    query = (
        select(ShippingQuote.artwork_id).distinct()
        .join(Artwork, Artwork.id == ShippingQuote.artwork_id)
        .join(ArtistProfile, ArtistProfile.id == Artwork.artist_id)
        .join(artist, artist.id == ArtistProfile.user_id)
        .join(buyer, buyer.id == ShippingQuote.buyer_id)
        .where(
            ShippingQuote.status.in_(OPEN_QUOTE_STATUSES),
            or_(
                not_(offerable), buyer.is_active.is_(False),
                and_(ShippingQuote.status == STATUS_QUOTED, ShippingQuote.expires_at <= now),
                and_(
                    ShippingQuote.status == STATUS_REQUESTED,
                    ShippingQuote.created_at <= now - REQUEST_VALIDITY,
                ),
            ),
        )
    )
    if buyer_id is not None:
        query = query.where(ShippingQuote.buyer_id == buyer_id)
    ids = (await db.execute(query)).scalars().all()
    await db.commit()  # end the read's transaction; each artwork takes its own lock
    for artwork_id in ids:
        # One artwork failing (a lock timeout, a bad row) must not stop the rest.
        try:
            artwork = (
                await db.execute(
                    select(Artwork).where(Artwork.id == artwork_id).with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().one()
            await refresh_artwork_quotes(db, artwork, now)
            await db.commit()
        except Exception:  # noqa: BLE001
            log.exception("quote sweep failed for artwork %s; continuing", artwork_id)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
