import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from sqlalchemy import select, and_, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.artist_profile import ArtistProfile
from app.models.artwork import ARTWORK_SUBJECTS, Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.models.wishlist_item import WishlistItem
from app.services.artworks import primary_preview_urls
from app.services.artist_tier import TIERS, effective_tier, tier_sql
from app.services.badges import compute_badge
from app.services.pagination import encode_cursor, decode_cursor
from app.services.teaser import TEASER_LIMIT

PUBLIC_STATUSES = (ArtworkStatus.published, ArtworkStatus.reserved, ArtworkStatus.sold)

# The default order: admin display priority first (higher earlier, negative last, issue #114),
# then newest, with id as a deterministic tiebreak (many rows can share a NULL/equal
# published_at); get_featured_artworks and get_teaser_artwork_ids must agree on this order.
_NEWEST_FIRST = (
    Artwork.display_priority.desc(),
    Artwork.published_at.desc().nullslast(),
    Artwork.id.desc(),
)

SORT_COLUMNS = {
    "newest": Artwork.published_at,
    "price_asc": Artwork.price,
    "price_desc": Artwork.price,
    # No auctions table yet, so there's no real "time until close" to sort by - this falls
    # back to newest-first rather than erroring on an otherwise-valid PRD sort value.
    "ending_soon": Artwork.published_at,
}


# How many other works of a series the artwork page carries.
SERIES_LIMIT = 12


class InvalidCursorError(Exception):
    pass


def artwork_card_dict(
    artwork: Artwork,
    artist_slug: str,
    artist_display_name: str,
    preview_url: str | None,
    artist_tier: str,
) -> dict:
    return {
        "id": str(artwork.id),
        "slug": artwork.slug,
        "title": artwork.title,
        "artist": {"slug": artist_slug, "display_name": artist_display_name, "tier": artist_tier},
        "primary_image_url": artwork.primary_image_url,
        "primary_preview_url": preview_url,
        "medium": artwork.medium,
        "dimensions": artwork.dimensions,
        "year": artwork.year,
        "listing_type": artwork.listing_type,
        "status": artwork.status,
        "badge": compute_badge(artwork.listing_type, artwork.status, artwork.sold),
        "price": str(artwork.price) if artwork.price is not None else None,
        "sold": artwork.sold,
        "sold_price": str(artwork.sold_price) if artwork.sold_price is not None else None,
        "auction": None,
        "in_wishlist": False,
    }


def public_artwork_condition():
    """SQL condition for "a visitor may see this artwork", over Artwork joined through
    ArtistProfile to User: published/reserved/sold, and the artist's user account is active (a
    deactivated user's profile and works disappear from every public surface; reactivating brings
    them back)."""
    return and_(Artwork.status.in_(PUBLIC_STATUSES), User.is_active.is_(True))


def artist_publicly_visible_condition():
    """SQL condition for "a visitor may see this artist", over ArtistProfile joined to User: the
    account is active and at least one of their artworks is published, reserved or sold. Derived
    on every query, never stored, so the first approval shows the artist and losing the last
    public work hides them again. Studio and /me views do not use it."""
    work = aliased(Artwork)  # its own FROM entry, so it also works inside an artwork query
    has_public_work = (
        select(work.id)
        .where(work.artist_id == ArtistProfile.id, work.status.in_(PUBLIC_STATUSES))
        .exists()
    )
    return and_(User.is_active.is_(True), has_public_work)


def _public_artworks():
    """Artworks a visitor may see, with their artist's slug, name and effective tier."""
    return (
        select(Artwork, ArtistProfile.slug, ArtistProfile.display_name, tier_sql().label("tier"))
        .join(ArtistProfile, Artwork.artist_id == ArtistProfile.id)
        .join(User, User.id == ArtistProfile.user_id)
        .where(public_artwork_condition())
    )


async def is_publicly_visible(db: AsyncSession, artwork_id: uuid.UUID) -> bool:
    found = await db.execute(_public_artworks().where(Artwork.id == artwork_id).limit(1))
    return found.first() is not None


async def public_artwork_links(
    db: AsyncSession, artwork_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict]:
    """{id: {slug, title}} for those of these works that are publicly visible."""
    if not artwork_ids:
        return {}
    rows = await db.execute(_public_artworks().where(Artwork.id.in_(artwork_ids)))
    return {a.id: {"slug": a.slug, "title": a.title} for a, *_ in rows.all()}


async def wishlisted_ids(
    db: AsyncSession, viewer_id: uuid.UUID | None, artwork_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of these works the viewer has hearted: one query, none for an anonymous viewer."""
    if viewer_id is None or not artwork_ids:
        return set()
    found = await db.execute(
        select(WishlistItem.artwork_id).where(
            WishlistItem.user_id == viewer_id, WishlistItem.artwork_id.in_(artwork_ids)
        )
    )
    return set(found.scalars().all())


async def _artwork_cards(
    db: AsyncSession, rows, viewer_id: uuid.UUID | None = None
) -> list[dict]:
    """Cards for (artwork, artist slug, artist name, ...) rows, with one preview lookup and one
    wishlist lookup for all of them."""
    ids = [r[0].id for r in rows]
    previews = await primary_preview_urls(db, ids)
    hearted = await wishlisted_ids(db, viewer_id, ids)
    cards = [artwork_card_dict(r[0], r[1], r[2], previews.get(r[0].id), r[3]) for r in rows]
    for card, artwork_id in zip(cards, ids):
        card["in_wishlist"] = artwork_id in hearted
    return cards


async def list_public_artworks(
    db: AsyncSession,
    *,
    listing_type: str | None = None,
    category: str | None = None,
    subject: str | None = None,
    artist_id: uuid.UUID | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    tier: str | None = None,
    q: str | None = None,
    sort: str = "newest",
    limit: int = 24,
    cursor: str | None = None,
    only_ids: set[uuid.UUID] | None = None,
    viewer_id: uuid.UUID | None = None,
) -> tuple[list[dict], str | None]:
    sort_col = SORT_COLUMNS.get(sort, Artwork.published_at)
    descending = sort != "price_asc"
    # Admin display priority leads the newest-first order only; price sorts ignore it.
    by_priority = sort_col is Artwork.published_at

    query = _public_artworks()
    if only_ids is not None:
        query = query.where(Artwork.id.in_(list(only_ids)))
    if listing_type is not None:
        query = query.where(Artwork.listing_type == listing_type)
    if category is not None:
        query = query.where(Artwork.category == category)
    if subject is not None:
        query = query.where(Artwork.subject == subject)
    if artist_id is not None:
        query = query.where(Artwork.artist_id == artist_id)
    if min_price is not None:
        query = query.where(Artwork.price >= min_price)
    if max_price is not None:
        query = query.where(Artwork.price <= max_price)
    if sort in ("price_asc", "price_desc"):
        query = query.where(Artwork.price.isnot(None))
    if tier is not None:
        query = query.where(tier_sql() == tier)
    if q:
        query = query.where(Artwork.title.ilike(f"%{q}%"))

    if cursor:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise InvalidCursorError("Invalid cursor")
        raw_value, cursor_id = decoded
        try:
            if by_priority:
                # "<priority>|<published_at>"; a cursor without the priority (issued before
                # display priority existed) is read as priority 0.
                raw_priority, sep, raw_when = raw_value.rpartition("|")
                cursor_priority = int(raw_priority) if sep else 0
                cursor_value = datetime.fromisoformat(raw_when)
            elif sort_col is Artwork.published_at:
                cursor_value = datetime.fromisoformat(raw_value)
            else:
                cursor_value = Decimal(raw_value)
        except (ValueError, InvalidOperation, TypeError):
            raise InvalidCursorError("Invalid cursor")

        if by_priority:
            query = query.where(
                or_(
                    Artwork.display_priority < cursor_priority,
                    and_(
                        Artwork.display_priority == cursor_priority,
                        or_(
                            sort_col < cursor_value,
                            and_(sort_col == cursor_value, Artwork.id < cursor_id),
                        ),
                    ),
                )
            )
        elif descending:
            query = query.where(
                or_(sort_col < cursor_value, and_(sort_col == cursor_value, Artwork.id < cursor_id))
            )
        else:
            query = query.where(
                or_(sort_col > cursor_value, and_(sort_col == cursor_value, Artwork.id > cursor_id))
            )

    if sort_col is Artwork.published_at:
        order = sort_col.desc().nullslast() if descending else sort_col.asc().nullslast()
    else:
        order = sort_col.desc() if descending else sort_col.asc()
    id_order = Artwork.id.desc() if descending else Artwork.id.asc()
    if by_priority:
        query = query.order_by(Artwork.display_priority.desc(), order, id_order)
    else:
        query = query.order_by(order, id_order)
    query = query.limit(limit + 1)

    rows = (await db.execute(query)).all()

    has_more = len(rows) > limit
    rows = rows[:limit]
    items = await _artwork_cards(db, rows, viewer_id)

    next_cursor = None
    if has_more and rows:
        last_artwork = rows[-1][0]
        last_sort_value = getattr(last_artwork, sort_col.key)
        if last_sort_value is not None:
            if by_priority:
                last_sort_value = f"{last_artwork.display_priority}|{last_sort_value.isoformat()}"
            next_cursor = encode_cursor(last_sort_value, last_artwork.id)

    return items, next_cursor


async def get_teaser_artwork_ids(db: AsyncSession) -> set[uuid.UUID]:
    """The works a logged-out visitor may see anywhere: a sample of TEASER_LIMIT plus the three
    "featured" per listing type shown on the homepage.

    The sample takes the newest half from each artist tier so Master and Emerging both show (a
    run of new Emerging uploads must not crowd every Master work out), then tops up with the
    newest overall until it has TEASER_LIMIT, so a catalogue with one tier behaves as before."""
    base = _public_artworks().with_only_columns(Artwork.id)
    ids: set[uuid.UUID] = set()
    for tier in TIERS:
        part = await db.execute(
            base.where(tier_sql() == tier).order_by(*_NEWEST_FIRST).limit(TEASER_LIMIT // 2)
        )
        ids.update(row[0] for row in part.all())
    if len(ids) < TEASER_LIMIT:
        newest = await db.execute(base.order_by(*_NEWEST_FIRST).limit(TEASER_LIMIT))
        for (artwork_id,) in newest.all():
            if len(ids) >= TEASER_LIMIT:
                break
            ids.add(artwork_id)
    for lt in (ListingType.sale, ListingType.auction, ListingType.display):
        featured = await db.execute(
            base.where(Artwork.listing_type == lt).order_by(*_NEWEST_FIRST).limit(3)
        )
        ids.update(row[0] for row in featured.all())
    return ids


async def get_artwork_by_slug(
    db: AsyncSession,
    slug: str,
    only_ids: set[uuid.UUID] | None = None,
    viewer_id: uuid.UUID | None = None,
) -> dict | None:
    query = _public_artworks().where(Artwork.slug == slug)
    if only_ids is not None:
        query = query.where(Artwork.id.in_(list(only_ids)))
    row = (await db.execute(query)).first()
    if row is None:
        return None
    artwork, artist_slug, artist_display_name, artist_tier = row

    images = (
        (
            await db.execute(
                select(ArtworkImage)
                .where(ArtworkImage.artwork_id == artwork.id)
                .order_by(ArtworkImage.sort_order)
            )
        )
        .scalars()
        .all()
    )

    primary_preview = next((img.preview_url for img in images if img.is_primary), None)
    card = artwork_card_dict(
        artwork, artist_slug, artist_display_name, primary_preview, artist_tier
    )
    card["in_wishlist"] = artwork.id in await wishlisted_ids(db, viewer_id, [artwork.id])
    series_rows = []
    if artwork.series:
        others = _public_artworks().where(
            Artwork.artist_id == artwork.artist_id,
            func.lower(Artwork.series) == func.lower(artwork.series),
            Artwork.id != artwork.id,
        )
        if only_ids is not None:
            others = others.where(Artwork.id.in_(list(only_ids)))
        series_rows = (
            await db.execute(others.order_by(*_NEWEST_FIRST).limit(SERIES_LIMIT))
        ).all()
    card.update(
        {
            "subject": artwork.subject,
            "series": artwork.series,
            "series_artworks": await _artwork_cards(db, series_rows, viewer_id),
            "description": artwork.description,
            "width_cm": str(artwork.width_cm) if artwork.width_cm is not None else None,
            "height_cm": str(artwork.height_cm) if artwork.height_cm is not None else None,
            "category": artwork.category,
            "view_count": artwork.view_count,
            "images": [
                {
                    "url": img.url,
                    "alt_text": img.alt_text,
                    "sort_order": img.sort_order,
                    "is_primary": img.is_primary,
                }
                for img in images
            ],
        }
    )
    return card


async def subject_counts(db: AsyncSession) -> list[dict]:
    """Every subject in list order with how many publicly visible works carry it."""
    query = (
        _public_artworks()
        .with_only_columns(Artwork.subject, func.count())
        .group_by(Artwork.subject)
    )
    counts = dict((await db.execute(query)).all())
    return [{"value": s, "count": counts.get(s, 0)} for s in ARTWORK_SUBJECTS]


async def get_featured_artworks(db: AsyncSession, viewer_id: uuid.UUID | None = None) -> dict:
    rows_by_type = {}
    for lt in (ListingType.sale, ListingType.auction, ListingType.display):
        query = (
            _public_artworks().where(Artwork.listing_type == lt).order_by(*_NEWEST_FIRST).limit(3)
        )
        rows_by_type[lt.value] = (await db.execute(query)).all()
    cards = iter(
        await _artwork_cards(db, [r for rows in rows_by_type.values() for r in rows], viewer_id)
    )
    return {lt: [next(cards) for _ in rows] for lt, rows in rows_by_type.items()}


def _artist_card_dict(artist: ArtistProfile, avatar_url: str | None) -> dict:
    return {
        "tier": effective_tier(artist.years_practising, artist.tier_override),
        "slug": artist.slug,
        "display_name": artist.display_name,
        "primary_medium": artist.primary_medium,
        "cover_image_url": artist.cover_image_url,
        "avatar_url": avatar_url,
        "is_featured": artist.is_featured,
    }


async def list_artists(
    db: AsyncSession, *, tier: str | None = None, limit: int = 24, cursor: str | None = None
) -> tuple[list[dict], str | None]:
    query = (
        select(ArtistProfile, User.avatar_url)
        .join(User, User.id == ArtistProfile.user_id)
        .where(artist_publicly_visible_condition())
    )
    if tier is not None:
        query = query.where(tier_sql() == tier)

    if cursor:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise InvalidCursorError("Invalid cursor")
        raw_value, cursor_id = decoded
        try:
            cursor_value = datetime.fromisoformat(raw_value)
        except (ValueError, TypeError):
            raise InvalidCursorError("Invalid cursor")
        query = query.where(
            or_(
                ArtistProfile.approved_at < cursor_value,
                and_(ArtistProfile.approved_at == cursor_value, ArtistProfile.id < cursor_id),
            )
        )

    query = query.order_by(ArtistProfile.approved_at.desc(), ArtistProfile.id.desc()).limit(limit + 1)
    pairs = (await db.execute(query)).all()
    rows = [a for a, _ in pairs]
    avatars = {a.id: url for a, url in pairs}

    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_artist_card_dict(a, avatars[a.id]) for a in rows]

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        if last.approved_at is not None:
            next_cursor = encode_cursor(last.approved_at, last.id)

    return items, next_cursor


async def get_artist_by_slug(
    db: AsyncSession,
    slug: str,
    only_ids: set[uuid.UUID] | None = None,
    viewer_id: uuid.UUID | None = None,
) -> dict | None:
    found = (
        await db.execute(
            select(ArtistProfile, User.avatar_url)
            .join(User, User.id == ArtistProfile.user_id)
            .where(ArtistProfile.slug == slug)
            .where(artist_publicly_visible_condition())
        )
    ).first()
    if found is None:
        return None
    artist, avatar_url = found

    works_query = _public_artworks().where(Artwork.artist_id == artist.id).order_by(*_NEWEST_FIRST)
    if only_ids is not None:
        works_query = works_query.where(Artwork.id.in_(list(only_ids)))
    rows = (await db.execute(works_query)).all()
    works = await _artwork_cards(db, rows, viewer_id)

    card = _artist_card_dict(artist, avatar_url)
    card.update(
        {
            "statement": artist.statement,
            "years_practising": artist.years_practising,
            "website_url": artist.website_url,
            "instagram": artist.instagram,
            "approved_at": artist.approved_at,
            "works": works,
        }
    )
    return card


async def list_wishlist_artworks(
    db: AsyncSession, user_id: uuid.UUID, *, limit: int, cursor: str | None
) -> tuple[list[dict], str | None]:
    """The user's hearted works that are still publicly visible, newest added first (keyset on
    created_at then artwork id). Works that have gone private are skipped, not deleted."""
    query = (
        _public_artworks()
        .add_columns(WishlistItem.created_at)
        .join(WishlistItem, WishlistItem.artwork_id == Artwork.id)
        .where(WishlistItem.user_id == user_id)
    )
    if cursor:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise InvalidCursorError("Invalid cursor")
        raw_value, cursor_id = decoded
        try:
            cursor_value = datetime.fromisoformat(raw_value)
        except (ValueError, TypeError):
            raise InvalidCursorError("Invalid cursor")
        query = query.where(
            or_(
                WishlistItem.created_at < cursor_value,
                and_(WishlistItem.created_at == cursor_value, WishlistItem.artwork_id < cursor_id),
            )
        )
    query = query.order_by(WishlistItem.created_at.desc(), WishlistItem.artwork_id.desc()).limit(
        limit + 1
    )
    rows = (await db.execute(query)).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    # Everything here is hearted by definition; skip the membership query.
    previews = await primary_preview_urls(db, [r[0].id for r in rows])
    items = []
    for artwork, artist_slug, artist_name, artist_tier, _ in rows:
        card = artwork_card_dict(
            artwork, artist_slug, artist_name, previews.get(artwork.id), artist_tier
        )
        card["in_wishlist"] = True
        items.append(card)
    next_cursor = None
    if has_more and rows:
        next_cursor = encode_cursor(rows[-1][4], rows[-1][0].id)
    return items, next_cursor
