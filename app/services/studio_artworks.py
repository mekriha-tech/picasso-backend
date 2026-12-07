"""Artist Studio: an approved artist's own artworks (PRD 4.7, issues #42 and #49).

This module only adds what is specific to the artist: ownership (another artist's id is "not
found"), what she may not change, and the status transitions she may make. Field validation,
rules 8 and 10, slugs, publish checks and soft delete are the same code the admin panel uses
(app.services.artwork_admin / artworks).

`owner_id` is always the caller's own artist profile id, taken from the auth gate and never from
the request. Every mutation locks the artwork row first.
"""
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.services import artwork_admin
from app.services import artworks as artworks_service
from app.services.artwork_images import ARTWORK_NOT_FOUND, ArtworkNotFoundError, lock_artwork
from app.services.pagination import decode_cursor, encode_cursor

RECENT_LIMIT = 5

# The only fields an artist can set. Anything else in a request (status, sold, sold_price,
# is_featured, artist_id, slug) is dropped.
EDITABLE_FIELDS = (
    "title", "description", "year", "medium", "dimensions", "width_cm", "height_cm",
    "category", "listing_type", "price",
)

LOCKED_MESSAGE = "Sold or reserved artworks can't change title, price or listing type."
PUBLISH_STATE_MESSAGE = "Only draft or unlisted artworks can be published."
UNLIST_STATE_MESSAGE = "Only published artworks can be unlisted."


class ArtworkConflictError(Exception):
    """The artwork's current state does not allow this change (409)."""


class InvalidCursorError(Exception):
    pass


def card_view(artwork: Artwork, preview_url: str | None) -> dict:
    return {
        "id": artwork.id,
        "title": artwork.title,
        "slug": artwork.slug,
        "listing_type": artwork.listing_type.value,
        "status": artwork.status.value,
        "primary_image_url": artwork.primary_image_url,
        "primary_preview_url": preview_url,
        "created_at": artwork.created_at,
    }


def _money(value) -> str | None:
    return None if value is None else str(value)


async def detail_view(db: AsyncSession, artwork: Artwork) -> dict:
    previews = await artworks_service.primary_preview_urls(db, [artwork.id])
    return {
        **card_view(artwork, previews.get(artwork.id)),
        "description": artwork.description,
        "year": artwork.year,
        "medium": artwork.medium,
        "dimensions": artwork.dimensions,
        "width_cm": _money(artwork.width_cm),
        "height_cm": _money(artwork.height_cm),
        "category": artwork.category,
        "price": _money(artwork.price),
        "sold": artwork.sold,
        "updated_at": artwork.updated_at,
    }


def _mine(owner_id: uuid.UUID):
    return (Artwork.artist_id == owner_id, Artwork.deleted_at.is_(None))


async def get_own_artwork(db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID) -> Artwork:
    """Any status except soft-deleted. Another artist's id is indistinguishable from unknown."""
    artwork = (
        await db.execute(select(Artwork).where(Artwork.id == artwork_id, *_mine(owner_id)))
    ).scalars().first()
    if artwork is None:
        raise ArtworkNotFoundError(ARTWORK_NOT_FOUND)
    return artwork


async def list_own_artworks(
    db: AsyncSession,
    owner_id: uuid.UUID,
    *,
    listing_type: ListingType | None = None,
    limit: int = 24,
    cursor: str | None = None,
) -> tuple[list[dict], str | None]:
    query = select(Artwork).where(*_mine(owner_id))
    if listing_type is not None:
        query = query.where(Artwork.listing_type == listing_type)
    if cursor:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise InvalidCursorError("Invalid cursor")
        raw_value, cursor_id = decoded
        try:
            created_at = datetime.fromisoformat(raw_value)
        except ValueError:
            raise InvalidCursorError("Invalid cursor")
        query = query.where(
            or_(
                Artwork.created_at < created_at,
                and_(Artwork.created_at == created_at, Artwork.id < cursor_id),
            )
        )
    query = query.order_by(Artwork.created_at.desc(), Artwork.id.desc()).limit(limit + 1)
    rows = list((await db.execute(query)).scalars().all())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
    previews = await artworks_service.primary_preview_urls(db, [a.id for a in rows])
    return [card_view(a, previews.get(a.id)) for a in rows], next_cursor


async def overview(db: AsyncSession, owner_id: uuid.UUID) -> dict:
    by_status = {s.value: 0 for s in ArtworkStatus}
    by_listing_type = {t.value: 0 for t in ListingType}
    counts = await db.execute(
        select(Artwork.status, Artwork.listing_type, func.count())
        .where(*_mine(owner_id))
        .group_by(Artwork.status, Artwork.listing_type)
    )
    for status, listing_type, count in counts.all():
        by_status[status.value] += count
        by_listing_type[listing_type.value] += count
    recent, _ = await list_own_artworks(db, owner_id, limit=RECENT_LIMIT)
    return {
        "total": sum(by_status.values()),
        "by_status": by_status,
        "by_listing_type": by_listing_type,
        "recent": recent,
    }


def _form_value(value) -> str:
    if value is None:
        return ""
    return value.value if isinstance(value, ListingType) else str(value)


async def create_own_artwork(db: AsyncSession, owner_id: uuid.UUID, data: dict) -> Artwork:
    """Always a draft for the caller's own profile. Raises ArtworkValidationError."""
    raw = {name: _form_value(data.get(name)) for name in EDITABLE_FIELDS}
    raw["listing_type"] = raw["listing_type"] or ListingType.display.value
    raw["artist_id"] = str(owner_id)
    return await artwork_admin.create_artwork(db, raw)


def _same_price(raw: str, current) -> bool:
    if not raw.strip():
        return current is None
    try:
        return current is not None and Decimal(raw.strip()) == Decimal(current)
    except InvalidOperation:
        return False


async def update_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID, changes: dict
) -> Artwork:
    """PATCH semantics: only the supplied fields change; null or blank clears an optional one."""
    artwork = await lock_artwork(db, artwork_id, owner_id)
    changes = {k: v for k, v in changes.items() if k in EDITABLE_FIELDS}
    raw = {name: _form_value(getattr(artwork, name)) for name in EDITABLE_FIELDS}
    raw.update({name: _form_value(value) for name, value in changes.items()})
    raw["listing_type"] = raw["listing_type"] or artwork.listing_type.value

    if artwork.sold or artwork.status in (ArtworkStatus.reserved, ArtworkStatus.sold):
        # Re-sending an unchanged value (a form posting every field) is not an edit.
        if (
            raw["title"].strip() != artwork.title.strip()
            or raw["listing_type"] != artwork.listing_type.value
            or not _same_price(raw["price"], artwork.price)
        ):
            await db.rollback()
            raise ArtworkConflictError(LOCKED_MESSAGE)
    elif (
        raw["listing_type"] == ListingType.display.value
        and artwork.listing_type != ListingType.display
        and "price" not in changes
    ):
        raw["price"] = ""  # rule 8: display has no price; switching type drops the old one

    try:
        return await artwork_admin.update_artwork(db, artwork, raw)
    except artwork_admin.ArtworkValidationError:
        await db.rollback()
        raise


async def publish_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID
) -> Artwork:
    artwork = await lock_artwork(db, artwork_id, owner_id)
    if artwork.status not in (ArtworkStatus.draft, ArtworkStatus.unlisted):
        await db.rollback()
        raise ArtworkConflictError(PUBLISH_STATE_MESSAGE)
    try:
        # Rule 10 lives in set_artwork_status, shared with the admin endpoints.
        return await artworks_service.set_artwork_status(db, artwork, ArtworkStatus.published.value)
    except artworks_service.ArtworkNotPublishableError:
        await db.rollback()
        raise


async def unlist_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID
) -> Artwork:
    artwork = await lock_artwork(db, artwork_id, owner_id)
    if artwork.status != ArtworkStatus.published:
        await db.rollback()
        raise ArtworkConflictError(UNLIST_STATE_MESSAGE)
    return await artworks_service.set_artwork_status(db, artwork, ArtworkStatus.unlisted.value)


async def delete_own_artwork(db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID) -> None:
    artwork = await lock_artwork(db, artwork_id, owner_id)
    try:
        await artwork_admin.delete_artwork(db, artwork)  # soft; refuses sold and reserved
    except artwork_admin.ArtworkNotDeletableError:
        await db.rollback()
        raise
