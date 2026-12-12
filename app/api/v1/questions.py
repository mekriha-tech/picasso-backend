from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.question import QuestionIn, QuestionOut, QuestionPage
from app.services import questions as questions_service


def _no_store(response: Response) -> None:
    # Per-user data: never stored by a shared cache.
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/me/questions", dependencies=[Depends(_no_store)])


@router.post("", response_model=QuestionOut, status_code=status.HTTP_201_CREATED)
async def ask_question_route(
    payload: QuestionIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await questions_service.ask(db, user.id, payload.message, payload.artwork_id)
    except questions_service.QuestionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("", response_model=QuestionPage)
async def list_questions_route(
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor = await questions_service.list_for_user(
            db, user.id, limit=limit, cursor=cursor
        )
    except questions_service.QuestionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return {"items": items, "next_cursor": next_cursor}
