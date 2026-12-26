"""The admin's choice of watermark strength for one artwork image.

Every render starts from the private original, never from an already marked copy. A change writes
the full and preview copies under NEW keys, points the database at them, and only then removes the
old ones, so there is never a moment with a broken image. An old object that something else still
points at is kept. Fingerprints of earlier copies are never removed, so a file downloaded before
the change is still traced by "Check an image".

Renders (preview and apply) run one at a time per process to bound memory.
"""
import asyncio
import logging
import re
import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.application_work import ApplicationWork
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.exhibition import Exhibition
from app.models.image_fingerprint import ImageFingerprint
from app.models.notification import Notification
from app.models.user import User
from app.services import artwork_images, fingerprints, image_processing, originals
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    storage_delete,
    storage_for_provider,
    storage_put,
)

logger = logging.getLogger(__name__)

PRESETS = (Decimal("0.05"), Decimal("0.12"), Decimal("0.18"), Decimal("0.24"))
MIN_STRENGTH, MAX_STRENGTH = Decimal("0.02"), Decimal("0.30")

INVALID_STRENGTH = (
    f"Watermark strength must be between {MIN_STRENGTH} and {MAX_STRENGTH}, with at most two decimals."
)
REUPLOAD = "Re-upload this image to change its watermark"
CHANGED_MEANWHILE = "This image changed while its watermark was being made. Please try again."
NOT_OURS = "This image is not stored by this environment, so its watermark cannot be changed."

_rendering = threading.Lock()


class WatermarkError(Exception):
    """Shown to the admin as it is."""


def parse_strength(value: str) -> Decimal:
    text = (value or "").strip()
    if not re.fullmatch(r"\d?(\.\d{1,2}0*)?", text) or not text:
        raise WatermarkError(INVALID_STRENGTH)
    strength = Decimal(text).quantize(Decimal("0.01"))
    if not MIN_STRENGTH <= strength <= MAX_STRENGTH:
        raise WatermarkError(INVALID_STRENGTH)
    return strength


def current_strength(image: ArtworkImage) -> Decimal | None:
    """None when unknown: an image from before originals were kept may carry an older mark."""
    if image.watermark_strength is not None:
        return image.watermark_strength.quantize(Decimal("0.01"))
    if image.original_storage_key and image.protected_at:
        return Decimal(str(image_processing.FULL_MARK_OPACITY))
    return None


def card_context(images: list[ArtworkImage]) -> dict:
    """What templates/watermark_controls.html needs."""
    return {
        "strengths": {i.id: current_strength(i) for i in images},
        "presets": PRESETS,
        "min_strength": MIN_STRENGTH,
        "max_strength": MAX_STRENGTH,
        "reupload_message": REUPLOAD,
    }


async def get_changeable(
    db: AsyncSession, artwork_id: uuid.UUID, image_id: uuid.UUID
) -> tuple[Artwork, ArtworkImage, int]:
    artwork = (
        await db.execute(select(Artwork).where(Artwork.id == artwork_id, Artwork.deleted_at.is_(None)))
    ).scalars().first()
    if artwork is None:
        raise WatermarkError(artwork_images.ARTWORK_NOT_FOUND)
    images = await artwork_images.list_images(db, artwork_id)
    image = next((i for i in images if i.id == image_id), None)
    if image is None:
        raise WatermarkError(artwork_images.IMAGE_NOT_FOUND)
    if not image.original_storage_key:
        raise WatermarkError(REUPLOAD)
    return artwork, image, len(images)


@dataclass(frozen=True)
class _Source:
    """What a render needs, copied off the row so no transaction is held while rendering."""

    provider: str
    key: str
    artist_name: str


async def _source(db: AsyncSession, image: ArtworkImage) -> _Source:
    name = await artwork_images._artist_name(db, image.artwork_id)
    return _Source(image.original_storage_provider, image.original_storage_key, name)


async def _render(storage: ImageStorage, source: _Source, render):
    """`render(original bytes)`, one at a time. The original is read inside the lock, so a waiting
    request holds no copy of it."""
    owner = originals.owner_of(source.provider, storage)
    if not owner.owns_private(source.key):
        raise WatermarkError(NOT_OURS)

    def work():
        with _rendering:
            try:
                data = b"".join(owner.open_private(source.key))
            except (StorageError, StorageNotConfiguredError):
                raise
            except Exception as exc:  # the connection can break while streaming
                logger.warning("Reading original %s failed: %s", source.key, type(exc).__name__)
                raise StorageError("Could not read the image from storage.") from exc
            return render(data)

    return await asyncio.to_thread(work)


async def preview(
    db: AsyncSession, storage: ImageStorage, artwork_id: uuid.UUID, image_id: uuid.UUID,
    strength: Decimal,
) -> bytes:
    """The full image at `strength`. Writes nothing anywhere."""
    _, image, _ = await get_changeable(db, artwork_id, image_id)
    source = await _source(db, image)
    await db.rollback()
    return await _render(
        storage, source,
        lambda data: image_processing.render_full_preview(data, source.artist_name, float(strength)),
    )


@dataclass
class Outcome:
    changed: bool
    kept: list[str] = field(default_factory=list)  # old keys something else still points at
    not_removed: list[str] = field(default_factory=list)  # old keys storage failed to delete


@dataclass
class Report:
    changed: int = 0
    unchanged: int = 0
    problems: list[str] = field(default_factory=list)
    kept: int = 0
    not_removed: int = 0

    @classmethod
    def of(cls, outcome: Outcome) -> "Report":
        report = cls()
        report.add(outcome)
        return report

    def add(self, outcome: Outcome) -> None:
        self.changed += outcome.changed
        self.unchanged += not outcome.changed
        self.kept += len(outcome.kept)
        self.not_removed += len(outcome.not_removed)

    def notice(self, strength: Decimal) -> str:
        parts = [f"Watermark {strength} applied to {self.changed} image(s)."]
        if self.unchanged:
            parts.append(f"{self.unchanged} already had it.")
        if self.kept:
            parts.append(f"{self.kept} old file(s) kept because something else still uses them.")
        if self.not_removed:
            parts.append(f"{self.not_removed} old file(s) could not be removed from storage.")
        return " ".join(parts)


async def apply_strength(
    db: AsyncSession, storage: ImageStorage, admin: User, artwork_id: uuid.UUID,
    image_id: uuid.UUID, strength: Decimal,
) -> Outcome:
    """Raises WatermarkError, StorageError or StorageNotConfiguredError with nothing changed."""
    admin_id, admin_email = admin.id, str(admin.email)  # a rollback expires the object
    _, image, _ = await get_changeable(db, artwork_id, image_id)
    if current_strength(image) == strength:
        await db.rollback()
        return Outcome(changed=False)
    provider, old_keys = image.storage_provider, (image.storage_key, image.preview_storage_key)
    old_urls = (image.url, image.preview_url)
    original_key = image.original_storage_key
    source = await _source(db, image)
    await db.rollback()

    if not provider:
        raise WatermarkError(NOT_OURS)
    display = storage if storage.provider == provider else storage_for_provider(provider)
    if not all(k and display.owns(k, u) for k, u in zip(old_keys, old_urls)):
        raise WatermarkError(NOT_OURS)

    processed = await _render(
        storage, source,
        lambda data: image_processing.process_image(data, source.artist_name, strength=float(strength)),
    )

    prefix = display.key_prefix
    new_keys = tuple(f"{prefix}/artworks/{secrets.token_hex(16)}.webp" for _ in range(2))
    uploaded: list[str] = []
    try:
        new_urls = []
        for key, data in zip(new_keys, (processed.full, processed.preview)):
            new_urls.append(await storage_put(display, key, data, processed.content_type))
            uploaded.append(key)

        artwork = await artwork_images.lock_artwork(db, artwork_id)
        row = (
            await db.execute(
                select(ArtworkImage)
                .where(ArtworkImage.id == image_id, ArtworkImage.artwork_id == artwork_id)
                .execution_options(populate_existing=True)
            )
        ).scalars().first()
        if row is None or (row.storage_key, row.original_storage_key) != (old_keys[0], original_key):
            raise WatermarkError(CHANGED_MEANWHILE)
        before = current_strength(row)
        row.url, row.preview_url = new_urls
        row.storage_key, row.preview_storage_key = new_keys
        row.width_px, row.height_px = processed.width, processed.height
        row.protected_at = datetime.now(timezone.utc)
        row.watermark_strength = strength
        if row.is_primary:
            artwork.primary_image_url = row.url

        # An approved application's photo shares these objects: it moves with them.
        works = await db.execute(
            select(ApplicationWork).where(
                ApplicationWork.storage_key == old_keys[0],
                ApplicationWork.preview_storage_key == old_keys[1],
            )
        )
        for work in works.scalars().all():
            work.image_url, work.preview_url = new_urls
            work.storage_key, work.preview_storage_key = new_keys
            work.protected_at = row.protected_at

        await _add_fingerprints(db, processed, image_id, artwork)
        await _audit(db, admin_id, admin_email, artwork, image_id, before, strength)
        await db.commit()
    except Exception:
        await db.rollback()
        for key in uploaded:  # never referenced by anything committed
            try:
                await storage_delete(display, key)
            except Exception:
                logger.warning("Could not clean up orphaned object %s", key)
        raise

    return await _remove_old(db, display, list(zip(old_keys, old_urls)))


async def _add_fingerprints(db, processed, image_id, artwork: Artwork) -> None:
    """Adds to the registry, never replaces. The perceptual hash often does not change with the
    strength, and (image, algorithm, hash) is unique."""
    known = (
        await db.execute(
            select(ImageFingerprint.id).where(
                ImageFingerprint.artwork_image_id == image_id,
                ImageFingerprint.hash == processed.phash,
            ).limit(1)
        )
    ).first()
    fingerprints.add_fingerprints(
        db, mark_id=processed.mark_id, phash=None if known else processed.phash,
        artwork_image_id=image_id, artwork_id=artwork.id, artist_profile_id=artwork.artist_id,
        source="reprocess",
    )


async def _audit(db, admin_id, admin_email, artwork, image_id, before, after) -> None:
    artist = (
        await db.execute(
            select(User)
            .join(ArtistProfile, ArtistProfile.user_id == User.id)
            .where(ArtistProfile.id == artwork.artist_id)
        )
    ).scalars().first()
    db.add(AdminAuditLog(
        actor_id=admin_id,
        actor_email=admin_email,
        target_user_id=artist.id if artist else None,
        target_email=str(artist.email) if artist else "",
        action=f"watermark_strength:{image_id}:{before if before is not None else 'unknown'}->{after}",
        artwork_id=artwork.id,
    ))


async def _referenced(db: AsyncSession, key: str, url: str) -> bool:
    """Whether any row still points at this object, by key or by URL."""
    queries = [
        select(ArtworkImage.id).where(or_(
            ArtworkImage.storage_key == key, ArtworkImage.preview_storage_key == key,
            ArtworkImage.url == url, ArtworkImage.preview_url == url,
        )),
        select(ApplicationWork.id).where(or_(
            ApplicationWork.storage_key == key, ApplicationWork.preview_storage_key == key,
            ApplicationWork.image_url == url, ApplicationWork.preview_url == url,
        )),
        select(Artwork.id).where(Artwork.primary_image_url == url),
        select(Exhibition.id).where(Exhibition.cover_image_url == url),
        select(ArtistProfile.id).where(ArtistProfile.cover_image_url == url),
        select(User.id).where(User.avatar_url == url),
        select(Notification.id).where(Notification.link_url == url),
    ]
    for query in queries:
        if (await db.execute(query.limit(1))).first() is not None:
            return True
    return False


async def _remove_old(db: AsyncSession, display: ImageStorage, old: list[tuple[str, str]]) -> Outcome:
    """Best effort, after the change is committed."""
    outcome = Outcome(changed=True)
    for key, url in old:
        try:
            if await _referenced(db, key, url):
                logger.info("Kept replaced object %s: still referenced", key)
                outcome.kept.append(key)
            else:
                await storage_delete(display, key)
        except Exception:
            logger.warning("Could not remove replaced object %s", key)
            outcome.not_removed.append(key)
    await db.rollback()
    return outcome


async def apply_to_all(
    db: AsyncSession, storage: ImageStorage, admin: User, artwork_id: uuid.UUID, strength: Decimal
) -> Report:
    """One image at a time; a failure is reported and the others still go ahead."""
    ids = [i.id for i in await artwork_images.list_images(db, artwork_id)]
    admin_id, admin_email = admin.id, str(admin.email)
    await db.rollback()
    report = Report()
    for number, image_id in enumerate(ids, 1):
        actor = User(id=admin_id, email=admin_email)  # detached copy: rollbacks do not expire it
        try:
            report.add(await apply_strength(db, storage, actor, artwork_id, image_id, strength))
        except (
            WatermarkError, StorageError, StorageNotConfiguredError,
            image_processing.InvalidImageError, image_processing.ImageTooLargeError,
            artwork_images.ArtworkNotFoundError,
        ) as exc:
            await db.rollback()
            report.problems.append(f"image {number}: {exc}")
    return report
