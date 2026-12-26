"""Bulk add of an artist's artworks from photos, and the review grid (issue #39).

Everything is validated by the existing services: image_processing / artwork_images for the file,
artwork_admin for the fields, artworks.set_artwork_status for publishing (PRD rules 8 and 10).
"""
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.services import artwork_admin, artwork_images, image_processing
from app.services import artworks as artworks_service
from app.services.storage import ImageStorage, StorageError

logger = logging.getLogger(__name__)

# One request processes at most this many photos, one at a time, to stay inside the host's
# request time and memory limits.
MAX_FILES_PER_BATCH = 12
MAX_REQUEST_BYTES = MAX_FILES_PER_BATCH * image_processing.MAX_UPLOAD_BYTES + 2 * 1024 * 1024
MAX_FILENAME_LENGTH = 255
MAX_TITLE_LENGTH = 200

# The review grid's inline fields. artist_id is deliberately absent: it cannot be changed here.
GRID_FIELDS = (
    "title", "year", "medium", "dimensions", "width_cm", "height_cm", "category",
    "listing_type", "price", "description", "subject", "series",
)
# Left alone when a submitted row does not carry them.
KEEP_IF_NOT_SENT = ("subject", "series")

SAVE_FAILED = "Something went wrong saving this file. Nothing was created for it."
DUPLICATE_TITLE = (
    "A draft titled “{title}” already exists for this artist, so this file was skipped. "
    "To add it anyway, tick the duplicates box and upload it again."
)
NOT_A_DRAFT = "This artwork is no longer a draft of this artist. Nothing was saved for it."


@dataclass
class UploadResult:
    filename: str
    outcome: str  # "created" | "duplicate" | "failed"
    message: str


@dataclass
class RowResult:
    artwork_id: uuid.UUID | None
    values: dict
    errors: list[str] = field(default_factory=list)
    saved: bool = False
    published: bool = False


async def get_artist_name(db: AsyncSession, artist_id: uuid.UUID) -> str | None:
    result = await db.execute(
        select(ArtistProfile.display_name).where(ArtistProfile.id == artist_id)
    )
    return result.scalars().first()


def _last_part(filename: str) -> str:
    return unicodedata.normalize("NFC", filename or "").replace("\\", "/").rsplit("/", 1)[-1]


def base_filename(filename: str) -> str:
    """The name without any directory part or control characters. For display and matching only."""
    name = "".join(c for c in _last_part(filename) if unicodedata.category(c)[0] != "C")
    return name.strip()[:MAX_FILENAME_LENGTH]


def filename_key(filename: str) -> str:
    return base_filename(filename).casefold()


def title_from_filename(filename: str) -> str:
    # Cut the extension before truncating, so a long name never keeps half of it.
    name = re.sub(
        r"\.(jpe?g|png|webp|gif|heic|heif|tiff?|bmp)$", "", _last_part(filename),
        flags=re.IGNORECASE,
    )
    name = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in name)
    name = " ".join(re.sub(r"[_\-]+", " ", name).split())
    return name[:MAX_TITLE_LENGTH].strip() or "Untitled"


async def draft_titles(db: AsyncSession, artist_id: uuid.UUID) -> set[str]:
    """Casefolded titles that count as "already uploaded": each draft's current title, and the
    title its photo's filename produced (so a retitled draft is still recognised)."""
    result = await db.execute(
        select(Artwork.title, Artwork.original_filename).where(
            Artwork.artist_id == artist_id,
            Artwork.status == ArtworkStatus.draft,
            Artwork.deleted_at.is_(None),
        )
    )
    titles: set[str] = set()
    for title, original in result.all():
        titles.add(title.casefold())
        if original:
            titles.add(title_from_filename(original).casefold())
    return titles


async def upload_photo(
    db: AsyncSession,
    storage: ImageStorage,
    artist_id: uuid.UUID,
    filename: str,
    data: bytes,
    existing_titles: set[str],
    allow_duplicate: bool = False,
) -> UploadResult:
    """One photo becomes one draft with that photo as primary image, or nothing at all.

    The draft is only flushed here; artwork_images.add_image commits it together with the image
    row, and rolls both back (deleting any stored objects) if storing or saving fails.
    """
    shown = base_filename(filename)
    title = title_from_filename(filename)
    if not allow_duplicate and title.casefold() in existing_titles:
        return UploadResult(shown, "duplicate", DUPLICATE_TITLE.format(title=title))

    raw = {"artist_id": str(artist_id), "title": title, "listing_type": ListingType.display.value}
    for attempt in range(3):
        try:
            clean = await artwork_admin.clean_artwork_form(db, raw)
            artwork = await artwork_admin.stage_draft(db, clean, original_filename=shown)
            await artwork_images.add_image(db, storage, artwork.id, data)
        except IntegrityError:  # slug raced with another create
            await db.rollback()
            if attempt < 2:
                continue
            logger.exception("Bulk upload could not create a draft")
            return UploadResult(shown, "failed", SAVE_FAILED)
        except (
            image_processing.InvalidImageError,
            image_processing.ImageTooLargeError,
            StorageError,
            artwork_admin.ArtworkValidationError,
        ) as exc:
            await db.rollback()
            return UploadResult(shown, "failed", str(exc))
        except Exception:  # one bad file must never stop the others
            await db.rollback()
            logger.exception("Bulk upload failed for one file")
            return UploadResult(shown, "failed", SAVE_FAILED)
        break
    existing_titles.add(title.casefold())
    return UploadResult(shown, "created", f"Draft “{title}” created.")


async def list_drafts(db: AsyncSession, artist_id: uuid.UUID) -> list[tuple[Artwork, str | None]]:
    """The artist's drafts with a thumbnail URL, oldest first."""
    result = await db.execute(
        select(Artwork, ArtworkImage.preview_url)
        .outerjoin(
            ArtworkImage,
            (ArtworkImage.artwork_id == Artwork.id) & ArtworkImage.is_primary,
        )
        .where(
            Artwork.artist_id == artist_id,
            Artwork.status == ArtworkStatus.draft,
            Artwork.deleted_at.is_(None),
        )
        .order_by(Artwork.created_at, Artwork.original_filename, Artwork.id)
    )
    return [(artwork, preview or artwork.primary_image_url) for artwork, preview in result.all()]


async def lock_draft(
    db: AsyncSession, artist_id: uuid.UUID, artwork_id: uuid.UUID
) -> Artwork | None:
    """Row-locks a live draft of this artist; None if it is not (or no longer) one."""
    result = await db.execute(
        select(Artwork)
        .where(
            Artwork.id == artwork_id,
            Artwork.artist_id == artist_id,
            Artwork.status == ArtworkStatus.draft,
            Artwork.deleted_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def _save_row(db: AsyncSession, artist_id: uuid.UUID, row: RowResult, publish: bool) -> None:
    artwork = await lock_draft(db, artist_id, row.artwork_id)
    if artwork is None:
        await db.rollback()
        row.errors.append(NOT_A_DRAFT)
        return
    try:
        await artwork_admin.update_artwork(db, artwork, row.values)
    except artwork_admin.ArtworkValidationError as exc:
        await db.rollback()
        row.errors.extend(exc.errors.values())
        missing = any(not row.values.get(n, "").strip() for n in ("title", "year", "medium"))
        if publish and missing and artwork_admin.PUBLISH_FIELDS_MESSAGE not in row.errors:
            row.errors.append(artwork_admin.PUBLISH_FIELDS_MESSAGE)
        return
    row.saved = True
    if not publish:
        return
    artwork = await lock_draft(db, artist_id, row.artwork_id)
    if artwork is None:
        await db.rollback()
        row.errors.append(NOT_A_DRAFT)
        return
    try:
        await artworks_service.set_artwork_status(db, artwork, ArtworkStatus.published.value)
    except artworks_service.ArtworkNotPublishableError as exc:
        await db.rollback()
        row.errors.append(str(exc))
        return
    row.published = True


async def save_review_rows(
    db: AsyncSession, artist_id: uuid.UUID, rows: list[tuple[str, dict, bool]]
) -> list[RowResult]:
    """Each row is validated and committed on its own: invalid rows never block valid ones."""
    results = []
    for raw_id, values, publish in rows:
        values = {
            name: values.get(name, "")
            for name in GRID_FIELDS
            if name in values or name not in KEEP_IF_NOT_SENT
        }
        try:
            artwork_id = uuid.UUID(raw_id)
        except ValueError:
            results.append(RowResult(None, values, errors=[NOT_A_DRAFT]))
            continue
        row = RowResult(artwork_id, values)
        await _save_row(db, artist_id, row, publish)
        results.append(row)
    return results
