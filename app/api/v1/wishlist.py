import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.catalogue import PaginatedArtworksOut
from app.schemas.wishlist import WishlistStateOut
from app.services import wishlist as wishlist_service
from app.services.catalogue import InvalidCursorError

# Per-user data: never stored by a shared cache.
NO_STORE = {"Cache-Control": "private, no-store"}


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = NO_STORE["Cache-Control"]


router = APIRouter(prefix="/me/wishlist", dependencies=[Depends(_no_store)])


@router.get("", response_model=PaginatedArtworksOut)
async def list_wishlist_route(
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor = await wishlist_service.list_for_user(
            db, user.id, limit=limit, cursor=cursor
        )
    except InvalidCursorError:
        raise HTTPException(status_code=400, detail="Invalid cursor")
    return {"items": items, "next_cursor": next_cursor, "teaser": False}


@router.post("/{artwork_id}", response_model=WishlistStateOut)
async def add_to_wishlist_route(
    artwork_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        await wishlist_service.add(db, user.id, artwork_id)
    except wishlist_service.ArtworkNotVisibleError:
        raise HTTPException(status_code=404, detail=wishlist_service.ARTWORK_NOT_FOUND_MESSAGE)
    except wishlist_service.WishlistFullError:
        raise HTTPException(status_code=409, detail=wishlist_service.WISHLIST_FULL_MESSAGE)
    return {"artwork_id": artwork_id, "in_wishlist": True}


@router.delete("/{artwork_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_from_wishlist_route(
    artwork_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await wishlist_service.remove(db, user.id, artwork_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE)
