"""Series names (issue #126): free text per artist, matched case-insensitively, so one artist
has one spelling of each."""
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artwork import Artwork


async def _names(db: AsyncSession, *where) -> list[tuple[uuid.UUID, str]]:
    """(artist id, series) of live works, oldest first."""
    rows = await db.execute(
        select(Artwork.artist_id, Artwork.series)
        .where(Artwork.series.is_not(None), Artwork.deleted_at.is_(None), *where)
        .order_by(Artwork.created_at, Artwork.id)
    )
    return [tuple(r) for r in rows.all()]


def _distinct(names) -> list[str]:
    found: dict[str, str] = {}
    for name in names:
        found.setdefault(name.casefold(), name)
    return [found[key] for key in sorted(found)]


async def canonical(
    db: AsyncSession, artist_id: uuid.UUID, name: str, own_id: uuid.UUID | None = None
) -> str:
    """The spelling another of the artist's works already uses, else `name`. `own_id` is left
    out, so the only work of a series can be re-cased."""
    where = [Artwork.artist_id == artist_id]
    if own_id is not None:
        where.append(Artwork.id != own_id)
    for _, existing in await _names(db, *where):
        if existing.casefold() == name.casefold():
            return existing
    return name


async def artist_series(db: AsyncSession, artist_id: uuid.UUID) -> list[str]:
    return _distinct(name for _, name in await _names(db, Artwork.artist_id == artist_id))


async def all_series(db: AsyncSession) -> dict[uuid.UUID, list[str]]:
    """Every artist's series names, for the admin panel's suggestions."""
    grouped: dict[uuid.UUID, list[str]] = {}
    for artist_id, name in await _names(db):
        grouped.setdefault(artist_id, []).append(name)
    return {artist_id: _distinct(names) for artist_id, names in grouped.items()}
