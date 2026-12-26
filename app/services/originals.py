"""The private copy of each uploaded artwork file (issue #120).

The uploaded file is kept as it arrived, with one exception: EXIF and XMP GPS values are
overwritten in place (same length, no re-encode, pixels untouched). It is stored through the
storage layer's private calls, under its own random key, and only the admin panel can read it.

Where new originals go is ORIGINALS_STORAGE, independent of where display images go; unset means
the same provider as the display images. Each row records its provider, which is what reads and
deletes use, so changing the setting never orphans a file.

A file over the storing provider's per-file limit (`private_max_bytes`; only Cloudinary has one)
is re-encoded to fit, and `original_compressed_from_bytes` records its uploaded size.

The `original_*` columns live on both `artwork_images` and `application_works`: an approved
application photo shares its objects with the artwork image made from it.
"""
import io
import logging
import re
import secrets
import threading
import zlib
from dataclasses import dataclass

from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.application_work import ApplicationWork
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services import storage as storage_mod
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    StorageTooLargeError,
    storage_delete_private,
    storage_put_private,
)

logger = logging.getLogger(__name__)

NOT_STORED = "Original not stored, re-upload to add it"
STORE_FAILED = "Could not store the original file in private storage, so nothing was uploaded."

_NEEDS = {
    "r2": "R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_PRIVATE_BUCKET "
          "(not the same bucket as R2_BUCKET)",
    "s3": "S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY and S3_PRIVATE_BUCKET (not the same bucket "
          "as S3_BUCKET)",
    "cloudinary": "CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET",
}


class OriginalsUnavailableError(StorageNotConfiguredError):
    """The provider originals should go to is not fully configured. The message is for the
    admin panel; the JSON API answers its usual 503."""


def unavailable_message(provider: str) -> str:
    return f"Original storage ({provider}) is not fully configured. It needs {_NEEDS.get(provider, 'its settings')}."


def destination(display: ImageStorage) -> ImageStorage:
    """Where this upload's original goes: ORIGINALS_STORAGE, else `display` (the provider the
    public copies go to). Raises, before anything is stored, if it cannot be kept."""
    storage = storage_mod.get_originals_storage() or display
    if storage.private_configured:
        return storage
    message = unavailable_message(storage_mod.settings.ORIGINALS_STORAGE or display.provider)
    logger.error("%s", message)
    raise OriginalsUnavailableError(f"{message} So nothing was uploaded.")


async def put(storage: ImageStorage, key: str, original: "Original") -> None:
    try:
        await storage_put_private(storage, key, original.data, original.content_type)
    except StorageTooLargeError:
        raise
    except StorageError as exc:
        raise StorageError(STORE_FAILED) from exc

COLUMNS = (
    "original_storage_provider", "original_storage_key", "original_width_px",
    "original_height_px", "original_size_bytes", "original_compressed_from_bytes",
)
_TYPES = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"), "WEBP": ("webp", "image/webp")}


@dataclass(frozen=True)
class Original:
    data: bytes
    ext: str
    content_type: str
    width: int
    height: int
    compressed_from: int | None = None  # uploaded byte size, when `data` was re-encoded


def prepare(data: bytes, max_bytes: int | None = None) -> Original:
    """Call only with bytes that image_processing already accepted. `max_bytes` is the storing
    provider's per-file limit; within it only the header is read."""
    if max_bytes is not None and len(data) > max_bytes:
        with _compressing:  # one full decode at a time
            return _compress(data, int(max_bytes * LIMIT_MARGIN))
    with Image.open(io.BytesIO(data)) as img:
        ext, content_type = _TYPES[img.format]
        width, height = img.size
        if img.getexif().get(0x0112) in (5, 6, 7, 8):  # shown rotated by a quarter turn
            width, height = height, width
    return Original(strip_location(data), ext, content_type, width, height)


# ---------- fitting a provider's per-file limit ----------

LIMIT_MARGIN = 0.95  # aim this far below the limit
# Each step is (scale of the uploaded pixel dimensions, quality): harder compression at full size
# first, then smaller pictures. Past the end of the ladder the scale keeps shrinking.
_JPEG_LADDER = ((1, 95), (1, 92), (1, 88), (1, 84), (1, 80), (0.85, 85), (0.7, 85), (0.6, 85))
_WEBP_LADDER = ((1, 92), (1, 85), (0.85, 85), (0.7, 85), (0.6, 85))  # slower to encode
_MAX_EDGE = {"JPEG": 65000, "WEBP": 16383}
# The WebP encoder needs about 25 bytes a pixel (1 GB at 40 MP; measured), so pictures with
# transparency are also capped in pixels.
_WEBP_MAX_PIXELS = 16_000_000
_compressing = threading.Lock()


def _steps(ladder):
    yield from ladder
    scale, quality = ladder[-1]
    while True:
        scale *= 0.75
        yield scale, quality


def _compress(data: bytes, target: int) -> Original:
    """An opaque picture becomes JPEG, one with transparency WebP. The colour profile is kept,
    the EXIF orientation is applied to the pixels and no other metadata (so no GPS) is carried."""
    img = Image.open(io.BytesIO(data))
    img.load()
    icc = img.info.get("icc_profile")
    ImageOps.exif_transpose(img, in_place=True)
    if img.mode.startswith("I"):  # 16-bit greyscale: convert() alone would clip to white
        img = img.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    elif img.mode == "1":
        img = img.convert("L")
    alpha = False
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        if img.mode in ("L", "LA"):
            icc = None  # a greyscale profile does not describe the RGB result
        if img.mode != "RGBA":
            img = img.convert("RGBA")
        alpha = img.getchannel("A").getextrema()[0] < 255
        if not alpha:
            img = img.convert("RGB")
    elif img.mode not in ("RGB", "L", "CMYK"):
        img = img.convert("RGB")

    fmt, ladder = ("WEBP", _WEBP_LADDER) if alpha else ("JPEG", _JPEG_LADDER)
    fits = min(1, _MAX_EDGE[fmt] / max(img.size))
    if fmt == "WEBP":
        fits = min(fits, (_WEBP_MAX_PIXELS / (img.width * img.height)) ** 0.5)
    for scale, quality in _steps(ladder):
        size = tuple(max(1, round(edge * min(scale, fits))) for edge in img.size)
        work = img if size == img.size else img.resize(size, Image.Resampling.LANCZOS)
        options = {"quality": quality}
        if icc:
            options["icc_profile"] = icc
        if fmt == "JPEG" and quality >= 90:
            options["subsampling"] = 0  # no colour detail lost at the high steps
        out = io.BytesIO()
        work.save(out, format=fmt, **options)
        if out.tell() <= target or size == (1, 1):
            break
    ext, content_type = _TYPES[fmt]
    return Original(out.getvalue(), ext, content_type, *size, compressed_from=len(data))


def new_key(storage: ImageStorage, ext: str) -> str:
    # Its own random name, so it cannot be derived from the public image's URL.
    return f"{storage.key_prefix}/originals/{secrets.token_hex(16)}.{ext}"


def content_type_for_key(key: str) -> str:
    ext = key.rsplit(".", 1)[-1]
    return next((ct for e, ct in _TYPES.values() if e == ext), "application/octet-stream")


def record(row, storage: ImageStorage, key: str, original: Original) -> None:
    row.original_storage_provider = storage.provider
    row.original_storage_key = key
    row.original_width_px = original.width
    row.original_height_px = original.height
    row.original_size_bytes = len(original.data)
    row.original_compressed_from_bytes = original.compressed_from


def copy(source, target) -> None:
    for name in COLUMNS:
        setattr(target, name, getattr(source, name))


def clear(row) -> None:
    for name in COLUMNS:
        setattr(row, name, None)


# ---------- location data ----------

_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
_XMP_GPS = (
    re.compile(rb"""exif:GPS\w+\s*=\s*(?:"[^"<>]*"|'[^'<>]*')"""),
    re.compile(rb"<exif:(GPS\w+)\b[^<>]*(?<!/)>.{0,2000}?</exif:\1>", re.DOTALL),
)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _png_chunks(data):
    """(type, data_start, data_length) of each chunk."""
    pos = len(_PNG_MAGIC)
    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        if pos + 12 + length > len(data):
            return
        yield data[pos + 4:pos + 8], pos + 8, length
        pos += 12 + length


def _tiff_starts(data: bytes) -> set[int]:
    starts = set()
    found = data.find(b"Exif\x00\x00")  # JPEG (also embedded secondary images), WebP
    while found != -1 and len(starts) < 32:
        starts.add(found + 6)
        found = data.find(b"Exif\x00\x00", found + 6)
    if data.startswith(_PNG_MAGIC):
        starts.update(start for kind, start, _ in _png_chunks(data) if kind == b"eXIf")
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        pos = 12
        while pos + 8 <= len(data):
            length = int.from_bytes(data[pos + 4:pos + 8], "little")
            if data[pos:pos + 4] == b"EXIF" and data[pos + 8:pos + 14] != b"Exif\x00\x00":
                starts.add(pos + 8)
            pos += 8 + length + (length & 1)
    return starts


def _gps_spans(data: bytes, tiff: int) -> list[tuple[int, int]]:
    """Byte ranges holding the GPS directory and its values in the TIFF block at `tiff`.
    Zeroing them leaves a valid, empty GPS directory."""
    order = {b"II*\x00": "little", b"MM\x00*": "big"}.get(data[tiff:tiff + 4])
    if order is None:
        return []

    def number(at: int, size: int) -> int:
        if at < 0 or at + size > len(data):
            raise ValueError("offset outside the file")
        return int.from_bytes(data[at:at + size], order)

    spans: list[tuple[int, int]] = []
    try:
        ifd, seen = tiff + number(tiff + 4, 4), set()
        while ifd != tiff and ifd not in seen and len(seen) < 8:
            seen.add(ifd)
            count = number(ifd, 2)
            for i in range(count):
                entry = ifd + 2 + 12 * i
                if number(entry, 2) != 0x8825:
                    continue
                gps = tiff + number(entry + 8, 4)
                entries = number(gps, 2)
                if not entries:
                    continue
                for j in range(entries):
                    item = gps + 2 + 12 * j
                    size = _TIFF_TYPE_SIZES.get(number(item + 2, 2), 1) * number(item + 4, 4)
                    if size > 4:
                        start = tiff + number(item + 8, 4)
                        if start + size <= len(data):
                            spans.append((start, start + size))
                spans.append((gps, min(len(data), gps + 2 + 12 * entries + 4)))
            ifd = tiff + number(ifd + 2 + 12 * count, 4)
    except ValueError:
        pass  # damaged metadata: clear what was found
    return spans


def strip_location(data: bytes) -> bytes:
    """`data` with GPS values overwritten in place; the same object when there are none. Covers
    EXIF (JPEG, PNG, WebP) and uncompressed XMP. Not covered: compressed PNG text chunks, maker
    notes, place names typed into captions, and video appended to "motion photos"."""
    # Bounded: a real photo has a few EXIF blocks, a crafted file could claim millions.
    tiffs = sorted(_tiff_starts(data))[:32]
    fills = [(start, end, 0) for tiff in tiffs for start, end in _gps_spans(data, tiff)]
    fills += [(m.start(), m.end(), 0x20) for pattern in _XMP_GPS for m in pattern.finditer(data)]
    if not fills:
        return data
    out = bytearray(data)
    for start, end, value in fills:
        out[start:end] = bytes([value]) * (end - start)
    if data.startswith(_PNG_MAGIC):
        for _, start, length in _png_chunks(data):
            if any(start < end and first < start + length for first, end, _ in fills):
                crc = zlib.crc32(out[start - 4:start + length])
                out[start + length:start + length + 4] = crc.to_bytes(4, "big")
    return bytes(out)


# ---------- deleting and reading ----------

def owner_of(provider: str, storage: ImageStorage | None = None, resolve=None) -> ImageStorage:
    """Storage holding an original recorded as `provider`, whatever the settings say now."""
    if storage is not None and storage.provider == provider and storage.private_configured:
        return storage
    return (resolve or storage_mod.private_storage_for_provider)(provider)


async def delete_for_image(
    db: AsyncSession, storage: ImageStorage | None, image: ArtworkImage, resolve=None
) -> None:
    """Deletes the image's private original and clears it from every row that pointed at it.
    Commits nothing; a storage failure raises."""
    key = image.original_storage_key
    if not key:
        return
    shared = await db.execute(
        select(ArtworkImage.id)
        .where(ArtworkImage.original_storage_key == key, ArtworkImage.id != image.id)
        .limit(1)
    )
    if shared.first() is None:
        owner = owner_of(image.original_storage_provider, storage, resolve)
        if owner.owns_private(key):
            await storage_delete_private(owner, key)
        works = await db.execute(
            select(ApplicationWork).where(ApplicationWork.original_storage_key == key)
        )
        for work in works.scalars().all():
            clear(work)
    clear(image)


async def purge_artwork(db: AsyncSession, storage: ImageStorage | None, artwork_id) -> None:
    """Best effort, after an artwork's deletion is committed. A row whose original could not be
    deleted keeps its key, so the object can still be found."""
    result = await db.execute(select(ArtworkImage).where(ArtworkImage.artwork_id == artwork_id))
    for image in result.scalars().all():
        try:
            await delete_for_image(db, storage, image)
        except Exception as exc:
            logger.warning(
                "Could not delete the original of image %s (%s)", image.id, type(exc).__name__
            )
    await db.commit()


async def record_download(db: AsyncSession, admin: User, image: ArtworkImage) -> None:
    """Who downloaded which original, and when (admin_audit_log.created_at)."""
    artist = (
        await db.execute(
            select(User)
            .join(ArtistProfile, ArtistProfile.user_id == User.id)
            .join(Artwork, Artwork.artist_id == ArtistProfile.id)
            .where(Artwork.id == image.artwork_id)
        )
    ).scalars().first()
    db.add(AdminAuditLog(
        actor_id=admin.id,
        actor_email=admin.email,
        target_user_id=artist.id if artist else None,
        target_email=artist.email if artist else "",
        action=f"download_original:{image.id}",
        artwork_id=image.artwork_id,
    ))
    await db.commit()
    logger.info("Original of image %s downloaded by admin %s", image.id, admin.id)
