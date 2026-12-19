"""Artist profile photo (`users.avatar_url`), shared by the admin "create artist" flow (issue #38)
and the artist's own profile editing (issue #41).

The photo goes through `image_processing.process_image` (validation, EXIF/GPS strip, WebP) and is
stored as ONE object, the 800px rendition, at `<environment>/artists/<random>.webp`. The key is
random and never derived from the upload's filename.

Two layers so callers can fit it into their own transaction:
- `upload_avatar` / `discard_uploaded_avatar`: storage only, no DB. The create-artist flow uses
  these so the upload happens inside its user+profile transaction and is undone if that fails.
- `store_artist_avatar`: the whole thing for an existing user (upload, set `avatar_url`, commit,
  then delete the PREVIOUS photo if, and only if, it is one of ours under `<env>/artists/`).
"""
import asyncio
import logging
import secrets
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.services import image_processing
from app.services.storage import (
    ImageStorage,
    StorageNotConfiguredError,
    storage_delete,
    storage_put,
)

logger = logging.getLogger(__name__)

AVATAR_DIR = "artists"


@dataclass(frozen=True)
class UploadedAvatar:
    key: str
    url: str


async def upload_avatar(storage: ImageStorage, data: bytes) -> UploadedAvatar:
    """Validates, re-encodes and stores `data`. Raises StorageNotConfiguredError,
    InvalidImageError, ImageTooLargeError or StorageError; nothing is left stored on failure."""
    if not storage.configured:
        raise StorageNotConfiguredError("Image storage is not configured.")
    processed = await asyncio.to_thread(image_processing.process_image, data, protect=False)
    key = f"{storage.key_prefix}/{AVATAR_DIR}/{secrets.token_hex(16)}.webp"
    url = await storage_put(storage, key, processed.preview, processed.content_type)
    return UploadedAvatar(key=key, url=url)


async def discard_uploaded_avatar(storage: ImageStorage, avatar: UploadedAvatar) -> None:
    """Best-effort removal of an object we uploaded but could not use."""
    try:
        await storage_delete(storage, avatar.key)
    except Exception:
        logger.warning("Could not clean up orphaned avatar object %s", avatar.key)


def owned_avatar_key(storage: ImageStorage, url: str | None) -> str | None:
    """The storage key behind `url` if it is an avatar object of THIS store and environment
    (`<env>/artists/...` and exactly that key's public URL); otherwise None. Google profile
    pictures, artwork images and other environments' objects are never ours to delete."""
    if not url or not storage.configured:
        return None
    base = storage.public_url("")
    if not url.startswith(base):
        return None
    key = url[len(base):]
    if not key.startswith(f"{storage.key_prefix}/{AVATAR_DIR}/"):
        return None
    return key if storage.owns(key, url) else None


async def delete_replaced_avatar(
    storage: ImageStorage, previous_url: str | None, current_url: str | None
) -> None:
    """Best-effort removal of a photo that is no longer used, if it is one of ours. Call only
    after the commit that stopped pointing at it."""
    previous = owned_avatar_key(storage, previous_url)
    if previous is None or previous == owned_avatar_key(storage, current_url):
        return
    try:
        await storage_delete(storage, previous)
    except Exception:
        logger.warning("Could not delete previous avatar object %s", previous)


async def store_artist_avatar(
    db: AsyncSession, storage: ImageStorage, user: User, data: bytes
) -> str:
    """Replaces `user`'s photo and commits; returns the new URL.

    On any failure the transaction is rolled back, the new object is deleted and the old photo is
    left exactly as it was. The previous object is deleted only after the commit succeeded, so a
    failure can never leave the user pointing at a deleted photo.
    """
    previous_url = user.avatar_url
    avatar = await upload_avatar(storage, data)
    try:
        user.avatar_url = avatar.url
        await db.commit()
    except Exception:
        await db.rollback()
        await discard_uploaded_avatar(storage, avatar)
        raise
    await delete_replaced_avatar(storage, previous_url, avatar.url)
    return avatar.url
