"""Artist Studio: an approved artist's own artworks (PRD 4.7, issues #42 and #49).

This module only adds what is specific to the artist: ownership (another artist's id is "not
found"), what she may not change, and the status transitions she may make. Field validation,
rules 8 and 10, slugs, publish checks and soft delete are the same code the admin panel uses
(app.services.artwork_admin / artworks).

Approval (issue #59): she submits a draft for review and an admin prices and approves it, or sends
it back. Price and listing type are never hers to set. While in review the work is frozen; once
approved (ever published) only its description changes, and she can unlist and republish it.

`owner_id` is always the caller's own artist profile id, taken from the auth gate and never from
the request. Every mutation locks the artwork row first.
"""
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.services import artwork_admin, licence
from app.services import artworks as artworks_service
from app.services.artwork_images import (
    ARTWORK_NOT_FOUND,
    PENDING_LOCKED,
    ArtworkNotFoundError,
    lock_artwork,
)
from app.services.pagination import decode_cursor, encode_cursor

RECENT_LIMIT = 5

# The only fields an artist can set. `listing_type` and `price` are checked separately and never
# written; anything else in a request (status, sold, sold_price, is_featured, artist_id, slug) is
# dropped.
EDITABLE_FIELDS = (
    "title", "description", "year", "medium", "dimensions", "width_cm", "height_cm", "category",
    "subject", "series",
)
DECIMAL_FIELDS = ("width_cm", "height_cm")

PRICE_SET_BY_ADMIN = "Canvico sets the price. Leave it empty."
LISTING_SET_BY_ADMIN = 'Canvico decides whether a work is for sale. Choose "On display".'
APPROVED_EDIT = (
    "This artwork has been approved, so only its description can be changed. "
    "Contact us to change anything else."
)
APPROVED_DELETE = (
    "This artwork has been approved, so you can't delete it. Contact us to have it removed."
)
NEEDS_REVIEW_MESSAGE = (
    "This artwork needs approval before it can be published. Submit it for review."
)
UNAPPROVED_UNLISTED_MESSAGE = "This artwork hasn't been approved yet. Contact us to publish it."
PENDING_PUBLISH_MESSAGE = (
    "This artwork is already waiting for review. It will be published once it is approved."
)
PUBLISH_STATE_MESSAGE = "Only draft or unlisted artworks can be published."
UNLIST_STATE_MESSAGE = "Only published artworks can be unlisted."
ALREADY_PENDING_MESSAGE = "This artwork is already waiting for review."
SUBMIT_STATE_MESSAGE = "Only draft artworks can be submitted for review."
WITHDRAW_STATE_MESSAGE = "Only artworks waiting for review can be withdrawn."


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
        "review_note": artwork.review_note,
        "approved": artworks_service.has_been_published(artwork),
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
        "subject": artwork.subject,
        "series": artwork.series,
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
    profile = (
        await db.execute(select(ArtistProfile).where(ArtistProfile.id == owner_id))
    ).scalars().one()
    return {
        "licence_accepted": licence.is_accepted(profile),
        "licence_accepted_at": profile.licence_accepted_at,
        "licence_terms_version": profile.licence_terms_version,
        "licence_current_terms_version": licence.LICENCE_TERMS_VERSION,
        "total": sum(by_status.values()),
        "by_status": by_status,
        "by_listing_type": by_listing_type,
        "recent": recent,
    }


def _form_value(value) -> str:
    return "" if value is None else str(value)


def _same_decimal(raw: str, current) -> bool:
    if not raw.strip():
        return current is None
    try:
        return current is not None and Decimal(raw.strip()) == Decimal(current)
    except InvalidOperation:
        return False


def _admin_field_errors(data: dict, listing_type: ListingType, price) -> dict[str, str]:
    """Errors for an attempt to set what only an admin sets. Absent, null, blank, `display` and an
    echo of the current value are all accepted, and none of them changes anything."""
    errors = {}
    sent_type = (data.get("listing_type") or "").strip()
    if sent_type not in ("", ListingType.display.value, listing_type.value):
        errors["listing_type"] = LISTING_SET_BY_ADMIN
    sent_price = (data.get("price") or "").strip()
    if sent_price and not _same_decimal(sent_price, price):
        errors["price"] = PRICE_SET_BY_ADMIN
    return errors


def _changed(artwork: Artwork, data: dict) -> dict[str, str]:
    """The sent editable fields whose value really differs from the stored one."""
    changed = {}
    for name in EDITABLE_FIELDS:
        if name not in data:
            continue
        raw, current = _form_value(data[name]), getattr(artwork, name)
        if name in DECIMAL_FIELDS:
            same = _same_decimal(raw, current)
        else:
            same = raw.replace("\r\n", "\n").strip() == _form_value(current).strip()
        if not same:
            changed[name] = raw
    return changed


async def create_own_artwork(db: AsyncSession, owner_id: uuid.UUID, data: dict) -> Artwork:
    """Always an unpriced display draft for the caller's own profile. Raises
    ArtworkValidationError."""
    errors = _admin_field_errors(data, ListingType.display, None)
    if errors:
        raise artwork_admin.ArtworkValidationError(errors)
    raw = {name: _form_value(data.get(name)) for name in EDITABLE_FIELDS}
    raw.update(artist_id=str(owner_id), listing_type=ListingType.display.value, price="")
    return await artwork_admin.create_artwork(db, raw)


async def _refuse(db: AsyncSession, message: str):
    await db.rollback()  # releases the row lock
    raise ArtworkConflictError(message)


async def update_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID, data: dict
) -> Artwork:
    """PATCH semantics: only the supplied fields change; null or blank clears an optional one."""
    artwork = await lock_artwork(db, artwork_id, owner_id)
    changed = _changed(artwork, data)
    errors = _admin_field_errors(data, artwork.listing_type, artwork.price)

    if artwork.status == ArtworkStatus.pending_review and (changed or errors):
        await _refuse(db, PENDING_LOCKED)
    if errors:
        await db.rollback()
        raise artwork_admin.ArtworkValidationError(errors)
    if artworks_service.has_been_published(artwork) and set(changed) - {"description"}:
        await _refuse(db, APPROVED_EDIT)
    if not changed:
        await db.commit()
        await db.refresh(artwork)
        return artwork

    raw = {**artwork_admin.form_values(artwork), **changed}
    try:
        return await artwork_admin.update_artwork(db, artwork, raw)
    except artwork_admin.ArtworkValidationError:
        await db.rollback()
        raise


async def _move(db: AsyncSession, artwork: Artwork, status: ArtworkStatus) -> Artwork:
    artworks_service.apply_status(artwork, status)
    await db.commit()
    await db.refresh(artwork)
    return artwork


async def submit_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID, licence_accepted: bool = False
) -> Artwork:
    artwork = await lock_artwork(db, artwork_id, owner_id)
    if artwork.status == ArtworkStatus.pending_review:
        await _refuse(db, ALREADY_PENDING_MESSAGE)
    if artwork.status != ArtworkStatus.draft:
        await _refuse(db, SUBMIT_STATE_MESSAGE)
    try:
        await artworks_service.check_publishable(db, artwork)
    except artworks_service.ArtworkNotPublishableError:
        await db.rollback()
        raise
    profile = (
        await db.execute(select(ArtistProfile).where(ArtistProfile.id == owner_id).with_for_update())
    ).scalars().one()
    try:
        licence.apply_acceptance(profile, licence_accepted)  # committed together with the move
    except licence.LicenceRequiredError as exc:
        await db.rollback()
        raise artwork_admin.ArtworkValidationError(
            {field: msgs[0] for field, msgs in exc.errors.items()}
        )
    return await _move(db, artwork, ArtworkStatus.pending_review)


async def withdraw_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID
) -> Artwork:
    artwork = await lock_artwork(db, artwork_id, owner_id)
    if artwork.status != ArtworkStatus.pending_review:
        await _refuse(db, WITHDRAW_STATE_MESSAGE)
    return await _move(db, artwork, ArtworkStatus.draft)


async def publish_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID
) -> Artwork:
    """Only puts an already approved, unlisted work back. First publication is the admin's."""
    artwork = await lock_artwork(db, artwork_id, owner_id)
    if artwork.status == ArtworkStatus.pending_review:
        await _refuse(db, PENDING_PUBLISH_MESSAGE)
    if artwork.status == ArtworkStatus.draft:
        await _refuse(db, NEEDS_REVIEW_MESSAGE)
    if artwork.status != ArtworkStatus.unlisted:
        await _refuse(db, PUBLISH_STATE_MESSAGE)
    if not artworks_service.has_been_published(artwork):
        await _refuse(db, UNAPPROVED_UNLISTED_MESSAGE)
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
        await _refuse(db, UNLIST_STATE_MESSAGE)
    return await artworks_service.set_artwork_status(db, artwork, ArtworkStatus.unlisted.value)


async def delete_own_artwork(
    db: AsyncSession, owner_id: uuid.UUID, artwork_id: uuid.UUID, storage=None
) -> None:
    artwork = await lock_artwork(db, artwork_id, owner_id)
    # Reserved and sold works are covered: both count as approved.
    if artworks_service.has_been_published(artwork):
        await _refuse(db, APPROVED_DELETE)
    await artwork_admin.delete_artwork(db, artwork, storage)  # soft
