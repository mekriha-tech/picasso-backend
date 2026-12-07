import uuid
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus
from app.models.artwork_image import ArtworkImage


class InvalidArtworkStatusError(Exception):
    pass


class ArtworkNotPublishableError(Exception):
    pass


class ArtworkGoneError(Exception):
    """The artwork was deleted before its row could be locked."""


PUBLIC_ARTWORK_STATUSES = {
    ArtworkStatus.published.value,
    ArtworkStatus.reserved.value,
    ArtworkStatus.sold.value,
}


async def list_artworks(
    db: AsyncSession, status: ArtworkStatus | str | None = None
) -> list[tuple[Artwork, str]]:
    query = (
        select(Artwork, ArtistProfile.display_name)
        .join(ArtistProfile, Artwork.artist_id == ArtistProfile.id)
        .where(Artwork.deleted_at.is_(None))
    )
    if status is not None:
        query = query.where(Artwork.status == status)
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


async def set_artwork_status(db: AsyncSession, artwork: Artwork, new_status: str) -> Artwork:
    valid_statuses = {s.value for s in ArtworkStatus}
    if new_status not in valid_statuses:
        raise InvalidArtworkStatusError(f"'{new_status}' is not a valid artwork status.")

    await lock_current(db, artwork)
    if new_status in PUBLIC_ARTWORK_STATUSES:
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

    artwork.status = ArtworkStatus(new_status)
    if new_status in PUBLIC_ARTWORK_STATUSES and artwork.published_at is None:
        artwork.published_at = func.now()
    await db.commit()
    await db.refresh(artwork)
    return artwork
