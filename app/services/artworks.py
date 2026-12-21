import uuid
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.order import Order, OrderStatus
from app.models.user import User
from app.services import notifications as notifications_service
from app.services import quote_state


class InvalidArtworkStatusError(Exception):
    pass


class ArtworkNotPublishableError(Exception):
    pass


class ArtworkHeldByOrderError(ArtworkNotPublishableError):
    """The work is reserved for a buyer who has not paid yet; cancel that order instead."""


HELD_BY_ORDER = (
    "This artwork is reserved for a buyer who has not paid yet. "
    "Cancel the pending order first (Orders), which releases the artwork."
)


class ArtworkGoneError(Exception):
    """The artwork was deleted before its row could be locked."""


ACTION_MARK_SOLD = "artwork_marked_sold"
ACTION_SALE_PRICE = "artwork_sale_price_changed"
ACTION_UNDO_SALE = "artwork_sale_undone"


PUBLIC_ARTWORK_STATUSES = {
    ArtworkStatus.published.value,
    ArtworkStatus.reserved.value,
    ArtworkStatus.sold.value,
}


async def list_artworks(
    db: AsyncSession,
    status: ArtworkStatus | str | None = None,
    *,
    pinned_only: bool = False,
    by_priority: bool = False,
) -> list[tuple[Artwork, str]]:
    query = (
        select(Artwork, ArtistProfile.display_name)
        .join(ArtistProfile, Artwork.artist_id == ArtistProfile.id)
        .where(Artwork.deleted_at.is_(None))
    )
    if status is not None:
        query = query.where(Artwork.status == status)
    if pinned_only:  # anything the admin moved off normal, up or down
        query = query.where(Artwork.display_priority != 0)
    if by_priority:
        query = query.order_by(Artwork.display_priority.desc(), Artwork.created_at.desc())
    else:
        query = query.order_by(Artwork.created_at.desc())
    result = await db.execute(query)
    return [(artwork, display_name) for artwork, display_name in result.all()]


async def primary_preview_urls(
    db: AsyncSession, artwork_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str | None]:
    """`primary_preview_url` for a whole page of artworks in one query. An id with no primary
    image row is absent; a primary image without a preview (external URL) maps to None."""
    if not artwork_ids:
        return {}
    result = await db.execute(
        select(ArtworkImage.artwork_id, ArtworkImage.preview_url).where(
            ArtworkImage.artwork_id.in_(artwork_ids), ArtworkImage.is_primary.is_(True)
        )
    )
    return dict(result.all())


async def admin_views(db: AsyncSession, artworks: list[Artwork]) -> list[dict]:
    """The admin JSON shape (ArtworkOut)."""
    previews = await primary_preview_urls(db, [a.id for a in artworks])
    return [
        {
            "id": a.id,
            "artist_id": a.artist_id,
            "title": a.title,
            "slug": a.slug,
            "listing_type": a.listing_type,
            "status": a.status,
            "primary_image_url": a.primary_image_url,
            "primary_preview_url": previews.get(a.id),
            "created_at": a.created_at,
        }
        for a in artworks
    ]


async def get_artwork_by_id(db: AsyncSession, artwork_id: uuid.UUID) -> Artwork | None:
    result = await db.execute(select(Artwork).where(Artwork.id == artwork_id, Artwork.deleted_at.is_(None))
    )
    return result.scalars().first()


def has_been_published(artwork: Artwork) -> bool:
    """`published_at` is set at first publish and never cleared. A public status or a recorded
    sale also counts, so a row missing the date is treated as published."""
    return (
        artwork.published_at is not None
        or artwork.status.value in PUBLIC_ARTWORK_STATUSES
        or bool(artwork.sold)
    )


async def lock_current(db: AsyncSession, artwork: Artwork) -> None:
    """SELECT ... FOR UPDATE on this artwork and reload it, so that a publish and a retitle
    cannot both act on stale state. The lock lasts until the caller's commit or rollback."""
    await db.refresh(artwork, with_for_update=True)
    if artwork.deleted_at is not None:
        raise ArtworkGoneError("Artwork not found.")


async def check_publishable(db: AsyncSession, artwork: Artwork) -> None:
    """PRD rule 10. Also what an artwork needs before it can be submitted for review."""
    if not artwork.title or not artwork.year or not artwork.medium:
        raise ArtworkNotPublishableError(
            "Artwork needs a title, year, and medium before it can be published."
        )
    image_result = await db.execute(
        select(ArtworkImage.id).where(ArtworkImage.artwork_id == artwork.id).limit(1)
    )
    if image_result.first() is None:
        raise ArtworkNotPublishableError(
            "Artwork needs at least one image before it can be published."
        )


def clear_sale(artwork: Artwork) -> None:
    artwork.sold = False
    artwork.sold_price = None
    artwork.sold_at = None
    artwork.listing_type_before_sale = None
    artwork.price_before_sale = None


def _record_sale(artwork: Artwork, sold_price: Decimal | None, sold_at: datetime | None) -> None:
    """PRD rule 20. Safe to repeat: a recorded sale keeps its price and date, unless a new price
    is given."""
    if sold_price is not None:
        artwork.sold_price = sold_price
    elif not artwork.sold and artwork.sold_price is None:
        artwork.sold_price = artwork.price  # stays empty for a work that had no price
    if artwork.sold_at is None:
        artwork.sold_at = sold_at or func.now()
    artwork.sold = True
    if artwork.listing_type != ListingType.display or artwork.price is not None:
        artwork.listing_type_before_sale = artwork.listing_type
        artwork.price_before_sale = artwork.price
        artwork.listing_type = ListingType.display
        artwork.price = None


def _undo_sale(artwork: Artwork) -> None:
    """The sale was a mistake: back to the listing it replaced. With nothing recorded the work
    simply stays as it is (on display, no price)."""
    if artwork.listing_type_before_sale is not None:
        artwork.listing_type = artwork.listing_type_before_sale
        artwork.price = artwork.price_before_sale
    clear_sale(artwork)


def apply_status(
    artwork: Artwork,
    new_status: ArtworkStatus,
    *,
    sold_price: Decimal | None = None,
    sold_at: datetime | None = None,
) -> None:
    """The bookkeeping of every status change, including rule 20 on the way into and out of
    `sold`. The caller locks the row, runs any checks and commits."""
    # Read before the status changes: leaving a public status must not forget that the work was
    # published, even on a row that has no date yet.
    published = new_status.value in PUBLIC_ARTWORK_STATUSES or has_been_published(artwork)
    if new_status != artwork.status:
        artwork.submitted_at = (
            datetime.now(timezone.utc) if new_status == ArtworkStatus.pending_review else None
        )
    if new_status != ArtworkStatus.draft:
        artwork.review_note = None
    # Only leaving `sold` itself undoes a sale. A hidden row that carries one (old data) keeps it
    # when published, so no other change can put a sold work back on sale.
    if new_status == ArtworkStatus.sold:
        _record_sale(artwork, sold_price, sold_at)
    elif artwork.status == ArtworkStatus.sold:
        _undo_sale(artwork)
    artwork.status = new_status
    if published and artwork.published_at is None:
        artwork.published_at = func.now()


async def add_audit(db: AsyncSession, actor: User, artwork: Artwork, action: str) -> None:
    """An AdminAuditLog row for a decision about an artwork; the target is its artist."""
    artist = (
        await db.execute(
            select(User)
            .join(ArtistProfile, ArtistProfile.user_id == User.id)
            .where(ArtistProfile.id == artwork.artist_id)
        )
    ).scalars().one()
    db.add(
        AdminAuditLog(
            actor_id=actor.id, actor_email=str(actor.email), target_user_id=artist.id,
            target_email=str(artist.email), action=action, artwork_id=artwork.id,
        )
    )


def _sale_action(
    artwork: Artwork, new_status: ArtworkStatus, sold_price: Decimal | None
) -> str | None:
    """What a status change does to the sale, for the audit log. Read before applying it."""
    was_sold = artwork.status == ArtworkStatus.sold
    if new_status != ArtworkStatus.sold:
        return ACTION_UNDO_SALE if was_sold else None
    if not was_sold or not artwork.sold:
        return ACTION_MARK_SOLD
    if sold_price is not None and sold_price != artwork.sold_price:
        return ACTION_SALE_PRICE
    return None


async def set_artwork_status(
    db: AsyncSession,
    artwork: Artwork,
    new_status: str,
    *,
    sold_price: Decimal | None = None,
    actor: User | None = None,
) -> Artwork:
    """`sold_price` is the amount actually paid, used only with `sold`. With an `actor` (admin
    paths), changes to a sale are audit logged."""
    valid_statuses = {s.value for s in ArtworkStatus}
    if new_status not in valid_statuses:
        raise InvalidArtworkStatusError(f"'{new_status}' is not a valid artwork status.")

    await lock_current(db, artwork)
    if new_status in PUBLIC_ARTWORK_STATUSES:
        await check_publishable(db, artwork)
    status = ArtworkStatus(new_status)
    if artwork.status == ArtworkStatus.reserved and status != ArtworkStatus.reserved:
        # A hand edit would strand the buyer's checkout. Taken under the artwork lock, the same
        # one every order change takes first.
        pending = await db.execute(
            select(Order.id).where(
                Order.artwork_id == artwork.id, Order.status == OrderStatus.pending_payment
            ).limit(1)
        )
        if pending.first() is not None:
            raise ArtworkHeldByOrderError(HELD_BY_ORDER)
    action = _sale_action(artwork, status, sold_price)
    was_in_review = artwork.status == ArtworkStatus.pending_review
    apply_status(artwork, status, sold_price=sold_price)
    await quote_state.refresh_artwork_quotes(db, artwork)
    if actor is not None and action is not None:
        await add_audit(db, actor, artwork, action)
    # Deciding a submitted work by hand is the same decision as in the review queue.
    if was_in_review and status == ArtworkStatus.published:
        await notifications_service.artwork_approved(db, artwork)
    elif was_in_review and status == ArtworkStatus.draft:
        await notifications_service.artwork_sent_back(db, artwork)
    await db.commit()
    await db.refresh(artwork)
    return artwork
