import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.models.exhibition import Exhibition, ExhibitionArtwork, ViewerKind
from app.services.artist_tier import tier_sql
from app.services.catalogue import artwork_card_dict, public_artwork_condition, wishlisted_ids


# The public order of galleries. The guest rule below depends on it: "first" is the first
# published gallery in exactly this order, so the owner rotates it by changing sort_order.
_PUBLIC_ORDER = (Exhibition.sort_order, Exhibition.created_at, Exhibition.id)


def _published():
    return select(Exhibition).where(Exhibition.is_published.is_(True))


def _card(ex: Exhibition, *, locked: bool) -> dict:
    """What everyone may see of a gallery, locked or not. Never add the tour URL or works here."""
    return {
        "id": str(ex.id),
        "title": ex.title,
        "slug": ex.slug,
        "cover_image_url": ex.cover_image_url,
        "viewer_kind": ex.viewer_kind,
        "description": ex.description,
        "locked": locked,
    }


async def list_published_exhibitions(
    db: AsyncSession, viewer_id: uuid.UUID | None = None
) -> list[dict]:
    """viewer_id None means a guest, for whom every gallery but the first is locked."""
    rows = await db.execute(_published().order_by(*_PUBLIC_ORDER))
    return [
        _card(ex, locked=viewer_id is None and position > 0)
        for position, ex in enumerate(rows.scalars().all())
    ]


async def _is_locked(db: AsyncSession, ex: Exhibition, viewer_id: uuid.UUID | None) -> bool:
    if viewer_id is not None:
        return False
    first_id = (
        await db.execute(
            _published().with_only_columns(Exhibition.id).order_by(*_PUBLIC_ORDER).limit(1)
        )
    ).scalar_one()
    return ex.id != first_id


def _dim(value) -> str | None:
    return str(value) if value is not None else None


async def _exhibition_artworks(
    db: AsyncSession,
    exhibition_id: uuid.UUID,
    viewer_id: uuid.UUID | None = None,
) -> list[dict]:
    query = (
        select(
            Artwork, ArtistProfile.slug, ArtistProfile.display_name, tier_sql(),
            ExhibitionArtwork.wall_position, ArtworkImage,
        )
        .join(ExhibitionArtwork, ExhibitionArtwork.artwork_id == Artwork.id)
        .join(ArtistProfile, Artwork.artist_id == ArtistProfile.id)
        .join(User, User.id == ArtistProfile.user_id)
        .outerjoin(
            ArtworkImage,
            (ArtworkImage.artwork_id == Artwork.id) & ArtworkImage.is_primary.is_(True),
        )
        .where(ExhibitionArtwork.exhibition_id == exhibition_id)
        .where(public_artwork_condition())
        .order_by(ExhibitionArtwork.wall_position.asc().nullslast(), Artwork.id)
    )
    items = []
    rows = (await db.execute(query)).all()
    hearted = await wishlisted_ids(db, viewer_id, [r[0].id for r in rows])
    for artwork, artist_slug, artist_name, artist_tier, wall_position, image in rows:
        preview = image.preview_url if image is not None else None
        card = artwork_card_dict(artwork, artist_slug, artist_name, preview, artist_tier)
        card["in_wishlist"] = artwork.id in hearted
        texture = None
        if image is not None:
            texture = preview or image.url
        card.update(
            {
                "wall_position": wall_position,
                "width_cm": _dim(artwork.width_cm),
                "height_cm": _dim(artwork.height_cm),
                "texture_url": texture or artwork.primary_image_url,
                "image_width_px": image.width_px if image is not None else None,
                "image_height_px": image.height_px if image is not None else None,
            }
        )
        items.append(card)
    return items


async def get_published_exhibition(
    db: AsyncSession, slug: str, viewer_id: uuid.UUID | None = None
) -> dict | None:
    ex = (await db.execute(_published().where(Exhibition.slug == slug))).scalar_one_or_none()
    if ex is None:
        return None
    locked = await _is_locked(db, ex, viewer_id)
    detail = _card(ex, locked=locked)
    # `teaser` is always False now (no gallery is partly shown); the field stays for the contract.
    detail.update({"starts_on": ex.starts_on, "ends_on": ex.ends_on, "teaser": False})
    if locked:
        return detail
    if ex.viewer_kind == ViewerKind.vendor_embed.value:
        detail["vr_tour_url"] = ex.vr_tour_url
    else:
        detail["artworks"] = await _exhibition_artworks(db, ex.id, viewer_id)
    return detail
