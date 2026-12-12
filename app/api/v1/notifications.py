from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.notification import MarkReadIn, NotificationPage
from app.services import notifications as notifications_service

# Per-user data: never stored by a shared cache.
NO_STORE = {"Cache-Control": "private, no-store"}


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = NO_STORE["Cache-Control"]


router = APIRouter(prefix="/me/notifications", dependencies=[Depends(_no_store)])


@router.get("", response_model=NotificationPage)
async def list_notifications_route(
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor, unread_count = await notifications_service.list_for_user(
            db, user.id, limit=limit, cursor=cursor
        )
    except notifications_service.InvalidCursorError:
        raise HTTPException(status_code=400, detail=notifications_service.INVALID_CURSOR)
    return {"items": items, "next_cursor": next_cursor, "unread_count": unread_count}


@router.post("/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_notifications_read_route(
    payload: MarkReadIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await notifications_service.mark_read(db, user.id, payload.ids if payload else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=NO_STORE)
