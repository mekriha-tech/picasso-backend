"""Admin create / edit / delete of artworks (used by the HTML admin panel).

Status changes stay in app.services.artworks.set_artwork_status; images in artwork_images.
"""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import ARTWORK_SUBJECTS, Artwork, ArtworkStatus, ListingType
from app.services import originals, quote_state
from app.services import series as series_service
from app.services.artworks import (
    PUBLIC_ARTWORK_STATUSES,
    apply_status,
    has_been_published,
    lock_current,
)
from app.services.slugs import generate_unique_slug, slugify
from app.services.storage import ImageStorage

MAX_PRICE = Decimal("9999999999.99")
MAX_DIMENSION_CM = Decimal("999999.99")

# Same copy the publish check in set_artwork_status uses.
PUBLISH_FIELDS_MESSAGE = "Artwork needs a title, year, and medium before it can be published."


class ArtworkValidationError(Exception):
    """Carries a {field: message} dict so the form can show each error next to its field."""

    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("; ".join(errors.values()))


class ArtworkNotDeletableError(Exception):
    pass


def _text(raw: dict, name: str) -> str | None:
    value = (raw.get(name) or "").strip()
    return value or None


def _decimal(raw: dict, name: str, errors: dict, label: str, max_value: Decimal) -> Decimal | None:
    value = _text(raw, name)
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        errors[name] = f"{label} must be a number."
        return None
    if not number.is_finite() or number <= 0 or number > max_value:
        errors[name] = f"{label} must be greater than 0."
        return None
    if number != number.quantize(Decimal("0.01")):
        errors[name] = f"{label} can have at most 2 decimal places."
        return None
    return number.quantize(Decimal("0.01"))


PRIORITY_ERROR = "Display priority must be a whole number from -100 to 100."
MIN_PRIORITY, MAX_PRIORITY = -100, 100


def parse_display_priority(value, errors: dict | None = None) -> int:
    """Blank is 0 (normal). Anything but a whole number in -100..100 is an error."""
    text = (str(value) if value is not None else "").strip()
    if not text:
        return 0
    body = text[1:] if text[0] in "+-" else text
    if not (body.isascii() and body.isdecimal()) or not MIN_PRIORITY <= int(text) <= MAX_PRIORITY:
        if errors is None:
            raise ArtworkValidationError({"display_priority": PRIORITY_ERROR})
        errors["display_priority"] = PRIORITY_ERROR
        return 0
    return int(text)


def parse_sale_price(value: str) -> Decimal | None:
    """The optional "actual sale price" an admin types when marking a work sold."""
    errors: dict[str, str] = {}
    price = _decimal({"sold_price": value}, "sold_price", errors, "Sale price", MAX_PRICE)
    if errors:
        raise ArtworkValidationError(errors)
    return price


SUBJECT_ERROR = "Choose a subject from the list."
MAX_SERIES_LENGTH = 100


async def _clean_tags(
    db: AsyncSession, raw: dict, artist_id: uuid.UUID | None, own_id: uuid.UUID | None,
    errors: dict,
) -> dict:
    """Subject and series (issue #126). Only what `raw` carries is returned: a form, CSV or
    request without them must not reset them. Blank clears."""
    clean: dict = {}
    if "subject" in raw:
        subject = _text(raw, "subject")
        if subject is not None and subject not in ARTWORK_SUBJECTS:
            errors["subject"] = SUBJECT_ERROR
        clean["subject"] = subject
    if "series" in raw:
        name = _text(raw, "series")
        if name is not None and len(name) > MAX_SERIES_LENGTH:
            errors["series"] = f"This can be at most {MAX_SERIES_LENGTH} characters."
        elif name is not None and artist_id is not None:
            name = await series_service.canonical(db, artist_id, name, own_id)
        clean["series"] = name
    return clean


async def set_tags(db: AsyncSession, artwork: Artwork, raw: dict) -> Artwork:
    """Changes only subject and series (the admin list's quick tagging), so a work that would
    fail the full edit form's checks can still be tagged."""
    await lock_current(db, artwork)
    errors: dict[str, str] = {}
    clean = await _clean_tags(db, raw, artwork.artist_id, artwork.id, errors)
    if errors:
        await db.rollback()
        raise ArtworkValidationError(errors)
    for key, value in clean.items():
        setattr(artwork, key, value)
    await db.commit()
    await db.refresh(artwork)
    return artwork


def form_values(artwork: Artwork) -> dict[str, str]:
    """An artwork's editable fields as the strings `clean_artwork_form` accepts."""

    def s(v):
        return "" if v is None else str(v)

    return {
        "artist_id": str(artwork.artist_id),
        "title": s(artwork.title),
        "year": s(artwork.year),
        "medium": s(artwork.medium),
        "dimensions": s(artwork.dimensions),
        "width_cm": s(artwork.width_cm),
        "height_cm": s(artwork.height_cm),
        "category": s(artwork.category),
        "subject": s(artwork.subject),
        "series": s(artwork.series),
        "listing_type": artwork.listing_type.value,
        "price": s(artwork.price),
        "description": s(artwork.description),
        "display_priority": str(artwork.display_priority or 0),
    }


async def clean_artwork_form(db: AsyncSession, raw: dict, existing: Artwork | None = None) -> dict:
    """Validates admin form input and returns clean column values, or raises
    ArtworkValidationError. Enforces the sale/display price rules (PRD rule 8) and, for artworks
    already published/reserved/sold, the publish requirements (rule 10) so an edit cannot strip
    them."""
    errors: dict[str, str] = {}
    clean: dict = {}

    artist_raw = _text(raw, "artist_id")
    if existing is not None and not artist_raw:
        clean["artist_id"] = existing.artist_id
    else:
        try:
            artist_id = uuid.UUID(artist_raw or "")
        except ValueError:
            artist_id = None
        found = None
        if artist_id is not None:
            found = (
                await db.execute(select(ArtistProfile.id).where(ArtistProfile.id == artist_id))
            ).first()
        if found is None:
            errors["artist_id"] = "Choose an artist."
        else:
            clean["artist_id"] = artist_id

    title = _text(raw, "title")
    if not title:
        errors["title"] = "Give the artwork a title."
    elif len(title) > 200:
        errors["title"] = "The title can be at most 200 characters."
    clean["title"] = title

    public = existing is not None and existing.status.value in PUBLIC_ARTWORK_STATUSES

    year = None
    year_raw = _text(raw, "year")
    if year_raw is not None:
        max_year = date.today().year + 1
        if not year_raw.isdecimal() or not 1000 <= int(year_raw) <= max_year:
            errors["year"] = f"Year must be between 1000 and {max_year}."
        else:
            year = int(year_raw)
    elif public:
        errors["year"] = PUBLISH_FIELDS_MESSAGE
    clean["year"] = year

    medium = _text(raw, "medium")
    if medium and len(medium) > 200:
        errors["medium"] = "The medium can be at most 200 characters."
    elif not medium and public:
        errors["medium"] = PUBLISH_FIELDS_MESSAGE
    clean["medium"] = medium

    for name, limit in (("dimensions", 200), ("category", 100), ("description", 10000)):
        value = _text(raw, name)
        if value and len(value) > limit:
            errors[name] = f"This can be at most {limit} characters."
        clean[name] = value

    clean["width_cm"] = _decimal(raw, "width_cm", errors, "Width", MAX_DIMENSION_CM)
    clean["height_cm"] = _decimal(raw, "height_cm", errors, "Height", MAX_DIMENSION_CM)

    listing = _text(raw, "listing_type") or (existing.listing_type.value if existing else "")
    is_existing_auction = existing is not None and existing.listing_type == ListingType.auction
    if listing not in {t.value for t in ListingType}:
        errors["listing_type"] = "Choose a listing type."
    elif listing == ListingType.auction.value and not is_existing_auction:
        # Rule 8: an auction listing needs an auction row, and auctions are not built yet.
        errors["listing_type"] = "Auction listings can't be created here yet."

    price = _decimal(raw, "price", errors, "Price", MAX_PRICE)
    if "price" not in errors:
        if listing == ListingType.sale.value and price is None:
            errors["price"] = "A price is required for items listed for sale."
        elif listing == ListingType.display.value and price is not None:
            errors["price"] = "Items on display only can't have a price."
    if listing == ListingType.auction.value and is_existing_auction:
        price = existing.price  # auction pricing is not edited here
    clean["price"] = price

    if existing is not None and (existing.sold or existing.status == ArtworkStatus.sold):
        old_price = Decimal(existing.price) if existing.price is not None else None
        if "listing_type" not in errors and "price" not in errors and (
            listing != existing.listing_type.value or price != old_price
        ):
            errors["listing_type"] = "Sold artworks can't change listing type or price."

    # Only when the form sends it: the review grid, CSV import and Studio share this validation
    # and must not reset a pin. Blank means normal (0).
    if "display_priority" in raw:
        clean["display_priority"] = parse_display_priority(raw.get("display_priority"), errors)

    clean.update(await _clean_tags(
        db, raw, clean.get("artist_id"), existing.id if existing else None, errors
    ))

    if errors:
        raise ArtworkValidationError(errors)
    clean["listing_type"] = ListingType(listing)
    return clean


# Paths under /artworks/ that would shadow a work with the same slug.
RESERVED_SLUGS = {"featured", "subjects"}


async def _free_slug(db: AsyncSession, title: str, own_id: uuid.UUID | None = None) -> str:
    """A slug for `title` no other artwork has. `own_id`'s current slug is not a collision."""
    query = select(Artwork.slug).where(Artwork.slug.like(f"{slugify(title)}%"))
    if own_id is not None:
        query = query.where(Artwork.id != own_id)
    taken = set((await db.execute(query)).scalars().all())
    return generate_unique_slug(title, taken | RESERVED_SLUGS)


async def stage_draft(
    db: AsyncSession, clean: dict, original_filename: str | None = None
) -> Artwork:
    """Adds and flushes (does NOT commit) a draft from `clean_artwork_form` output, so a caller
    can commit it together with other rows. An IntegrityError means the slug was taken by a
    concurrent create: roll back and retry."""
    artwork = Artwork(
        **clean,
        slug=await _free_slug(db, clean["title"]),
        status=ArtworkStatus.draft,
        original_filename=original_filename,
    )
    db.add(artwork)
    await db.flush()
    return artwork


async def create_artwork(db: AsyncSession, raw: dict) -> Artwork:
    """Creates a draft. Publishing goes through set_artwork_status, which enforces rule 10."""
    clean = await clean_artwork_form(db, raw)
    for attempt in range(3):
        try:
            artwork = await stage_draft(db, clean)
            await db.commit()
        except IntegrityError:  # slug raced with another create; recompute and retry
            await db.rollback()
            if attempt == 2:
                raise
            continue
        await db.refresh(artwork)
        return artwork
    raise RuntimeError("unreachable")


async def update_artwork(db: AsyncSession, artwork: Artwork, raw: dict) -> Artwork:
    """The only way an artwork's title is edited (admin edit, review grid, CSV, studio).

    The slug follows the title while the artwork has never been published; after that it is
    fixed, so public URLs stay stable (issue #55). Callers publishing in the same save must call
    this first. Raises ArtworkValidationError, or ArtworkGoneError if deleted meanwhile.
    """
    await lock_current(db, artwork)
    clean = await clean_artwork_form(db, raw, existing=artwork)
    for attempt in range(3):
        # Compared as slugs: a change of case or punctuation must not move the artwork.
        slug = None
        if not has_been_published(artwork) and slugify(clean["title"]) != slugify(artwork.title):
            slug = await _free_slug(db, clean["title"], own_id=artwork.id)
        try:
            # A savepoint, so that losing a slug race keeps the row lock for the retry.
            async with db.begin_nested():
                for key, value in clean.items():
                    setattr(artwork, key, value)
                if slug is not None:
                    artwork.slug = slug
            break
        except IntegrityError:
            if attempt == 2:
                raise
            await db.refresh(artwork)
    await db.commit()
    await db.refresh(artwork)
    return artwork


async def delete_artwork(
    db: AsyncSession, artwork: Artwork, storage: ImageStorage | None = None
) -> None:
    """Soft delete (PRD 4.7). Sold and reserved artworks are part of order history, so they
    stay. The display images are kept in storage so the artwork can be restored; the private
    originals are deleted. When auctions exist, an
    artwork whose auction has bids must be refused here too (rule 9)."""
    await lock_current(db, artwork)  # a sale recorded meanwhile must be seen
    if artwork.sold or artwork.status == ArtworkStatus.sold:
        raise ArtworkNotDeletableError("Sold artworks can't be deleted.")
    if artwork.status == ArtworkStatus.reserved:
        raise ArtworkNotDeletableError(
            "Reserved artworks can't be deleted until the reservation is released."
        )
    artwork.deleted_at = datetime.now(timezone.utc)
    apply_status(artwork, ArtworkStatus.removed)
    await quote_state.refresh_artwork_quotes(db, artwork)
    artwork_id = artwork.id
    await db.commit()
    await originals.purge_artwork(db, storage, artwork_id)


async def list_artist_choices(db: AsyncSession) -> list[tuple[uuid.UUID, str]]:
    result = await db.execute(
        select(ArtistProfile.id, ArtistProfile.display_name).order_by(ArtistProfile.display_name)
    )
    return [(i, n) for i, n in result.all()]
