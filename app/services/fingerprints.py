"""Reading and writing the image fingerprint registry (issue #111). Admin-only data.

Writers add rows to the caller's session and never commit: the fingerprints are saved in the same
transaction as the image they describe, so there is never an image without them (or the reverse).
"""
import uuid
from dataclasses import dataclass

import numpy as np
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.image_fingerprint import MARK_ALGORITHM, PHASH_ALGORITHM, ImageFingerprint
from app.services import perceptual_hash


def add_fingerprints(
    db: AsyncSession,
    *,
    mark_id: str | None,
    phash: str | None,
    artwork_image_id: uuid.UUID | None = None,
    application_work_id: uuid.UUID | None = None,
    artwork_id: uuid.UUID | None = None,
    artist_profile_id: uuid.UUID | None = None,
    source: str = "upload",
) -> None:
    common = dict(
        artwork_image_id=artwork_image_id, application_work_id=application_work_id,
        artwork_id=artwork_id, artist_profile_id=artist_profile_id, source=source,
    )
    if mark_id:
        db.add(ImageFingerprint(algorithm=MARK_ALGORITHM, hash=mark_id, **common))
    if phash:
        db.add(ImageFingerprint(algorithm=PHASH_ALGORITHM, hash=phash, **common))


async def link_application_work(
    db: AsyncSession, work_id: uuid.UUID, *, artwork_image_id: uuid.UUID, artwork_id: uuid.UUID,
    artist_profile_id: uuid.UUID,
) -> None:
    """An approved application's photo became an artwork image: point its fingerprints there."""
    await db.execute(
        update(ImageFingerprint)
        .where(ImageFingerprint.application_work_id == work_id)
        .values(artwork_image_id=artwork_image_id, artwork_id=artwork_id, artist_profile_id=artist_profile_id)
    )


async def has_phash(db: AsyncSession, artwork_image_id: uuid.UUID) -> bool:
    row = await db.execute(
        select(ImageFingerprint.id).where(
            ImageFingerprint.artwork_image_id == artwork_image_id,
            ImageFingerprint.algorithm == PHASH_ALGORITHM,
        ).limit(1)
    )
    return row.first() is not None


async def find_mark(db: AsyncSession, mark_id: str) -> ImageFingerprint | None:
    return (
        await db.execute(
            select(ImageFingerprint).where(
                ImageFingerprint.algorithm == MARK_ALGORITHM, ImageFingerprint.hash == mark_id
            )
        )
    ).scalars().first()


@dataclass
class HashMatch:
    row: ImageFingerprint
    distance: int
    orientation: str


async def nearest_hashes(
    db: AsyncSession, variants: dict[str, int], *, limit: int = 5, max_distance: int = perceptual_hash.POSSIBLE
) -> list[HashMatch]:
    """Registered hashes within `max_distance` bits of the suspect (or of its mirrored/rotated
    versions), closest first. One row per image (its best hash)."""
    rows = list(
        (await db.execute(select(ImageFingerprint).where(ImageFingerprint.algorithm == PHASH_ALGORITHM)))
        .scalars().all()
    )
    if not rows:
        return []
    stored = np.array([perceptual_hash.from_hex(r.hash) for r in rows], dtype=np.uint64)
    best = np.full(len(rows), 65, dtype=np.int64)
    label = [""] * len(rows)
    for name, value in variants.items():
        dist = np.bitwise_count(stored ^ np.uint64(value)).astype(np.int64)
        better = dist < best
        for idx in np.nonzero(better)[0]:
            label[idx] = name
        best = np.where(better, dist, best)
    out: list[HashMatch] = []
    seen: set = set()
    for idx in np.argsort(best, kind="stable"):
        if best[idx] > max_distance or len(out) >= limit:
            break
        row = rows[idx]
        key = row.artwork_image_id or row.application_work_id or row.id
        if key in seen:
            continue
        seen.add(key)
        out.append(HashMatch(row=row, distance=int(best[idx]), orientation=label[idx]))
    return out
