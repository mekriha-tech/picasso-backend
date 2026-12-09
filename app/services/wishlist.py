"""Wishlist (heart) rules, PRD 3.8 / 4.

Adding is idempotent and capped per user. Adds for one user are serialised on that user's row so
the cap cannot be beaten by parallel requests; the primary key is the backstop for a double add.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artwork import Artwork
from app.models.user import User
from app.models.wishlist_item import WishlistItem
from app.services import catalogue

WISHLIST_LIMIT = 500
WISHLIST_FULL_MESSAGE = "Your wishlist is full"
ARTWORK_NOT_FOUND_MESSAGE = "Artwork not found"


class ArtworkNotVisibleError(Exception):
    pass


class WishlistFullError(Exception):
    pass


async def _exists(db: AsyncSession, user_id: uuid.UUID, artwork_id: uuid.UUID) -> bool:
    found = await db.execute(
        select(WishlistItem.artwork_id).where(
            WishlistItem.user_id == user_id, WishlistItem.artwork_id == artwork_id
        )
    )
    return found.first() is not None


async def add(db: AsyncSession, user_id: uuid.UUID, artwork_id: uuid.UUID) -> bool:
    """Hearts a work. Returns True once it is on the list (new or already there).

    Raises ArtworkNotVisibleError (unknown or not publicly visible) or WishlistFullError.
    An item already on the list is a no-op even at the cap or if the work has since gone private.
    """
    # Serialise this user's adds (a no-op on SQLite, a row lock on Postgres) so count-then-insert
    # cannot overshoot the cap.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    if await _exists(db, user_id, artwork_id):
        await db.rollback()  # release the user-row lock
        return True
    if not await catalogue.is_publicly_visible(db, artwork_id):
        await db.rollback()
        raise ArtworkNotVisibleError
    count = (
        await db.execute(
            select(func.count()).select_from(WishlistItem).where(WishlistItem.user_id == user_id)
        )
    ).scalar_one()
    if count >= WISHLIST_LIMIT:
        await db.rollback()
        raise WishlistFullError
    # Python-side timestamp: microsecond resolution keeps "newest added first" exact.
    db.add(WishlistItem(user_id=user_id, artwork_id=artwork_id, created_at=datetime.now(timezone.utc)))
    try:
        await db.commit()
    except IntegrityError:
        # Lost a double-add race (primary key), or the work was deleted since the visibility check.
        await db.rollback()
        if await _exists(db, user_id, artwork_id):
            return True
        raise ArtworkNotVisibleError
    return True


async def remove(db: AsyncSession, user_id: uuid.UUID, artwork_id: uuid.UUID) -> None:
    """Un-hearts a work. Nothing to remove is fine, and visibility is irrelevant."""
    await db.execute(
        delete(WishlistItem).where(
            WishlistItem.user_id == user_id, WishlistItem.artwork_id == artwork_id
        )
    )
    await db.commit()


async def list_for_user(
    db: AsyncSession, user_id: uuid.UUID, *, limit: int, cursor: str | None
) -> tuple[list[dict], str | None]:
    return await catalogue.list_wishlist_artworks(db, user_id, limit=limit, cursor=cursor)
