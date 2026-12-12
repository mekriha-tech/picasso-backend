"""Questions panel (issue #89): list, detail, reply, close. Rules live in
app.services.questions; every POST needs the admin session and a CSRF token."""
import uuid
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.user import User
from app.services import questions as questions_service

router = APIRouter()

FILTER_LABELS = {"open": "Open", "answered": "Answered", "closed": "Closed", "all": "All"}


def _to_list(**params) -> RedirectResponse:
    return RedirectResponse(url="/admin/questions?" + urlencode(params), status_code=303)


def _to_detail(question_id: uuid.UUID, key: str, message: str) -> RedirectResponse:
    return RedirectResponse(
        url=f"/admin/questions/{question_id}?{key}={quote(message)}", status_code=303
    )


@router.get("/questions")
async def questions_list(
    request: Request,
    status: str = "open",
    page: int = 1,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    status = questions_service.normalise_filter(status)
    rows, total, pages = await questions_service.list_questions(db, status=status, page=page)
    page = min(max(page, 1), pages)

    def page_url(n: int) -> str:
        return "/admin/questions?" + urlencode({"status": status, "page": n})

    return templates.TemplateResponse(
        request,
        "questions_list.html",
        {
            "rows": rows, "total": total, "pages": pages, "page": page, "status": status,
            "filters": [(f, FILTER_LABELS[f]) for f in questions_service.FILTERS],
            "page_url": page_url, "error": error,
        },
    )


async def _detail_page(
    request: Request, db: AsyncSession, question_id: uuid.UUID, *, reply: str = "",
    error: str | None = None, notice: str | None = None, status_code: int = 200,
):
    row = await questions_service.get_detail(db, question_id)
    if row is None:
        return _to_list(error=questions_service.NOT_FOUND)
    return templates.TemplateResponse(
        request,
        "question_detail.html",
        {
            "r": row, "q": row.question, "reply": reply, "error": error, "notice": notice,
            "max_answer": questions_service.MAX_ANSWER_LENGTH,
        },
        status_code=status_code,
    )


@router.get("/questions/{question_id}")
async def question_detail(
    request: Request,
    question_id: uuid.UUID,
    error: str | None = None,
    notice: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    return await _detail_page(request, db, question_id, error=error, notice=notice)


@router.post("/questions/{question_id}/reply", dependencies=[Depends(verify_csrf)])
async def question_reply(
    request: Request,
    question_id: uuid.UUID,
    answer: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        await questions_service.answer(db, question_id, admin, answer)
    except questions_service.QuestionError as exc:
        if exc.status_code == 422:  # keep what was typed
            return await _detail_page(
                request, db, question_id, reply=answer, error=exc.detail, status_code=422
            )
        return _to_detail(question_id, "error", exc.detail)
    return _to_detail(question_id, "notice", "Reply sent.")


@router.post("/questions/{question_id}/close", dependencies=[Depends(verify_csrf)])
async def question_close(
    question_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        await questions_service.close(db, question_id)
    except questions_service.QuestionError as exc:
        return _to_detail(question_id, "error", exc.detail)
    return _to_detail(question_id, "notice", "Closed without a reply.")
