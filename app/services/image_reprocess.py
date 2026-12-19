"""Re-process the artwork images stored before image protection existed (issue #108, step 4).

Each unprotected image (protected_at IS NULL) is rebuilt from its stored full-size object:
1600px cap, watermark, copyright tag. See docs/STORAGE.md.

Safety properties:
- Dry run is the default. Nothing is written, changed or deleted unless `confirm=True`.
- An image is only touched when its full AND preview objects are in the private backup with the
  exact size of what is about to be replaced (verify_backed_up). No backup, no change.
- New objects get NEW random keys (same `<env>/artworks/<random>.webp` rule as uploads), so CDN
  and browser caches that hold the old, unmarked file (Cache-Control is immutable) can never
  serve it under the new URL. The row is updated only after both new objects are stored; each
  image is committed on its own, so an interrupted run loses nothing and re-running continues
  (processed rows have protected_at set and are no longer selected).
- The old public objects are kept unless `delete_old=True` (and then only after the row points at
  the new ones, and only if no other row still references them).
- application_works rows that share the old objects (an approved application's photo) are moved
  to the new objects too, so nothing keeps pointing at the old, unmarked file.
- Every change is appended to a JSON-lines log (old and new keys and URLs) for restoring.
"""
import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.application_work import ApplicationWork
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.services import image_processing
from app.services.image_backup import BackupTarget, verify_backed_up
from app.services.image_migration import Fetcher, _object_refs, default_fetcher
from app.services.storage import ImageStorage, storage_delete, storage_put

logger = logging.getLogger(__name__)

SAMPLE_SIZE = 3


class ReprocessRefused(Exception):
    pass


@dataclass
class Sample:
    image_id: str
    full_before: int
    full_after: int
    preview_before: int
    preview_after: int


@dataclass
class ReprocessReport:
    dry_run: bool = True
    images_candidates: int = 0  # rows still without protected_at on this provider
    would_reprocess: int = 0  # dry run only: ready (backup verified) and processable
    images_reprocessed: int = 0
    blocked_no_backup: int = 0
    skipped_not_owned: int = 0
    old_objects_deleted: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    samples: list[Sample] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        tag = "DRY RUN - nothing was written, changed or deleted. Add --confirm to apply.\n" if self.dry_run else ""
        out = [
            f"{tag}unprotected images on this provider:    {self.images_candidates}",
            f"ready (backup verified, decodes):           {self.would_reprocess if self.dry_run else self.images_reprocessed}",
            f"BLOCKED, not in the backup (or wrong size):  {self.blocked_no_backup}",
            f"skipped (not owned by this env):             {self.skipped_not_owned}",
            f"old public objects deleted:                  {self.old_objects_deleted}",
            f"total size before -> after (full+preview):   {self.bytes_before} -> {self.bytes_after} bytes",
            f"errors:                                      {len(self.errors)}",
        ]
        if self.samples:
            out.append(f"sample of {len(self.samples)} (bytes, before -> after):")
            for s in self.samples:
                out.append(
                    f"  image {s.image_id}: full {s.full_before} -> {s.full_after}, "
                    f"preview {s.preview_before} -> {s.preview_after}"
                )
        out += [f"  ! {e}" for e in self.errors]
        return out


def _random_key(storage: ImageStorage) -> str:
    return f"{storage.key_prefix}/artworks/{secrets.token_hex(16)}.webp"


async def _other_references(db: AsyncSession, image_id, keys: list[str]) -> bool:
    in_images = await db.execute(
        select(func.count()).select_from(ArtworkImage).where(
            ArtworkImage.id != image_id,
            or_(ArtworkImage.storage_key.in_(keys), ArtworkImage.preview_storage_key.in_(keys)),
        )
    )
    in_works = await db.execute(
        select(func.count()).select_from(ApplicationWork).where(
            or_(ApplicationWork.storage_key.in_(keys), ApplicationWork.preview_storage_key.in_(keys))
        )
    )
    return bool(in_images.scalar_one() or in_works.scalar_one())


def _append_log(path: Path, entry: dict) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
        fh.flush()


async def reprocess_images(
    db: AsyncSession,
    storage: ImageStorage,
    backup: BackupTarget,
    *,
    confirm: bool = False,
    delete_old: bool = False,
    limit: int | None = None,
    fetch: Fetcher = default_fetcher,
    log_path: Path | None = None,
) -> ReprocessReport:
    if not storage.configured:
        raise ReprocessRefused("The storage provider is not configured.")
    if delete_old and not confirm:
        delete_old = False  # a dry run never deletes
    if confirm and log_path is None:
        raise ReprocessRefused("A log path is required to apply changes.")
    report = ReprocessReport(dry_run=not confirm)

    ids = (
        await db.execute(
            select(ArtworkImage.id)
            .where(
                ArtworkImage.storage_provider == storage.provider,
                ArtworkImage.protected_at.is_(None),
                ArtworkImage.storage_key.is_not(None),
            )
            .order_by(ArtworkImage.id)
        )
    ).scalars().all()
    report.images_candidates = len(ids)
    if limit is not None:
        ids = ids[:limit]

    for image_id in ids:
        image = await db.get(ArtworkImage, image_id)
        refs = _object_refs(image)
        old = {
            "url": image.url, "preview_url": image.preview_url, "key": image.storage_key,
            "preview_key": image.preview_storage_key,
        }
        artwork_id = image.artwork_id
        await db.rollback()
        if len(refs) != 2 or not all(storage.owns(k, u) for k, u in refs):
            report.skipped_not_owned += 1
            continue
        try:
            fetched = [await asyncio.to_thread(fetch, u) for _, u in refs]
            if not all(verify_backed_up(backup, k, f.data) for (k, _), f in zip(refs, fetched)):
                report.blocked_no_backup += 1
                continue
            name = (
                await db.execute(
                    select(ArtistProfile.display_name)
                    .join(Artwork, Artwork.artist_id == ArtistProfile.id)
                    .where(Artwork.id == artwork_id)
                )
            ).scalar_one_or_none()
            await db.rollback()
            processed = await asyncio.to_thread(image_processing.process_image, fetched[0].data, name or "")
        except Exception as exc:
            await db.rollback()
            report.errors.append(f"image {image_id}: {type(exc).__name__}: {exc}")
            continue

        report.bytes_before += len(fetched[0].data) + len(fetched[1].data)
        report.bytes_after += len(processed.full) + len(processed.preview)
        if len(report.samples) < SAMPLE_SIZE:
            report.samples.append(Sample(
                str(image_id), len(fetched[0].data), len(processed.full),
                len(fetched[1].data), len(processed.preview),
            ))
        if not confirm:
            report.would_reprocess += 1
            continue

        new_full_key, new_preview_key = _random_key(storage), _random_key(storage)
        uploaded: list[str] = []
        try:
            new_url = await storage_put(storage, new_full_key, processed.full, processed.content_type)
            uploaded.append(new_full_key)
            new_preview_url = await storage_put(
                storage, new_preview_key, processed.preview, processed.content_type
            )
            uploaded.append(new_preview_key)

            row = await db.get(ArtworkImage, image_id)
            now = datetime.now(timezone.utc)
            row.url, row.preview_url = new_url, new_preview_url
            row.storage_key, row.preview_storage_key = new_full_key, new_preview_key
            row.width_px, row.height_px = processed.width, processed.height
            row.protected_at = now
            if row.is_primary:
                artwork = await db.get(Artwork, row.artwork_id)
                if artwork is not None and artwork.primary_image_url == old["url"]:
                    artwork.primary_image_url = new_url
            works = (
                await db.execute(
                    select(ApplicationWork).where(
                        ApplicationWork.storage_key == old["key"],
                        ApplicationWork.preview_storage_key == old["preview_key"],
                    )
                )
            ).scalars().all()
            for work in works:
                work.image_url, work.preview_url = new_url, new_preview_url
                work.storage_key, work.preview_storage_key = new_full_key, new_preview_key
                work.protected_at = now
            await db.commit()
        except Exception as exc:
            await db.rollback()
            for key in uploaded:
                try:
                    await storage_delete(storage, key)
                except Exception:
                    logger.warning("Could not clean up orphaned object %s", key)
            report.errors.append(f"image {image_id}: update failed ({type(exc).__name__}: {exc})")
            continue

        _append_log(log_path, {
            "image_id": str(image_id), "at": now.isoformat(),
            "old_key": old["key"], "old_preview_key": old["preview_key"],
            "old_url": old["url"], "old_preview_url": old["preview_url"],
            "new_key": new_full_key, "new_preview_key": new_preview_key,
            "new_url": new_url, "new_preview_url": new_preview_url,
        })
        report.images_reprocessed += 1

        if delete_old:
            old_keys = [old["key"], old["preview_key"]]
            if await _other_references(db, image_id, old_keys):
                continue  # something else still uses them: leave them
            for key in old_keys:
                try:
                    await storage_delete(storage, key)
                    report.old_objects_deleted += 1
                except Exception as exc:
                    report.errors.append(f"image {image_id}: could not delete old {key} ({type(exc).__name__})")
    return report
