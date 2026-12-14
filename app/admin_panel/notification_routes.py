"""Send notification (issue #100): compose, preview, send once, history. Rules live in
app.services.admin_messages; every POST needs the admin session and a CSRF token."""
import uuid
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.user import User
from app.services import admin_messages as messages_service

router = APIRouter()


async def compose_form(
    title: str = Form(default=""),
    message: str = Form(default=""),
    link: str = Form(default=""),
    audience: str = Form(default=""),
    q: str = Form(default=""),
    user_ids: list[str] = Form(default=[]),
) -> dict:
    """Everything typed so far; each step carries it to the next."""
    return {
        "title": title, "message": message, "link": link, "audience": audience, "q": q,
        "user_ids": user_ids,
    }


def _draft(form: dict) -> messages_service.Draft:
    return messages_service.validate(
        title=form["title"], body=form["message"], link=form["link"], audience=form["audience"],
        user_ids=form["user_ids"],
    )


async def _page(
    request: Request, db: AsyncSession, form: dict, *, page: int = 1, error: str | None = None,
    notice: str | None = None, status_code: int = 200,
):
    picked = await messages_service.users_by_id(db, messages_service.parse_ids(form["user_ids"]))
    found, more = await messages_service.search_users(db, form["q"])
    picked_ids = {u.id for u in picked}
    rows, page, pages = await messages_service.history(db, page=page)
    return templates.TemplateResponse(
        request,
        "notifications.html",
        {
            "f": form, "picked": picked, "found": [u for u in found if u.id not in picked_ids],
            "matches": len(found), "more": more, "rows": rows, "page": page, "pages": pages,
            "labels": messages_service.AUDIENCE_LABELS, "limits": messages_service,
            "error": error, "notice": notice,
        },
        status_code=status_code,
    )


EMPTY_FORM = {"title": "", "message": "", "link": "", "audience": "", "q": "", "user_ids": []}


@router.get("/notifications")
async def notifications_page(
    request: Request,
    page: int = 1,
    to: str | None = None,
    notice: str | None = None,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """`to` (a user id, linked from the Artists list) only pre-fills the form."""
    form = EMPTY_FORM
    if to is not None:
        if await messages_service.users_by_id(db, messages_service.parse_ids([to])):
            form = {**EMPTY_FORM, "audience": "selected", "user_ids": [to]}
        else:
            error = messages_service.NOT_AVAILABLE
    return await _page(request, db, form, page=page, notice=notice, error=error)


@router.post("/notifications/compose", dependencies=[Depends(verify_csrf)])
async def notification_compose(
    request: Request,
    form: dict = Depends(compose_form),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Search for users, or come back from the preview to edit. Sends nothing."""
    return await _page(request, db, form)


@router.post("/notifications/preview", dependencies=[Depends(verify_csrf)])
async def notification_preview(
    request: Request,
    form: dict = Depends(compose_form),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        draft = _draft(form)
        users = await messages_service.recipients(db, draft)
    except messages_service.MessageError as exc:
        return await _page(request, db, form, error=str(exc), status_code=422)
    return templates.TemplateResponse(
        request,
        "notification_preview.html",
        {
            "f": form, "draft": draft, "users": users, "count": len(users),
            "label": messages_service.AUDIENCE_LABELS[draft.audience],
            "skipped": await messages_service.deactivated_count(db, draft.user_ids),
            "send_id": uuid.uuid4(),
        },
    )


@router.post("/notifications/send", dependencies=[Depends(verify_csrf)])
async def notification_send(
    request: Request,
    send_id: str = Form(default=""),
    form: dict = Depends(compose_form),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        ids = messages_service.parse_ids([send_id])
        if not ids:
            raise messages_service.MessageError(messages_service.NO_SEND_ID)
        count = await messages_service.send(db, admin, ids[0], _draft(form))
    except messages_service.AlreadySentError as exc:
        return RedirectResponse(
            "/admin/notifications?" + urlencode({"error": str(exc)}), status_code=303
        )
    except messages_service.MessageError as exc:
        return await _page(request, db, form, error=str(exc), status_code=422)
    notice = f"Sent to {count} user{'' if count == 1 else 's'}."
    return RedirectResponse("/admin/notifications?" + urlencode({"notice": notice}), status_code=303)
