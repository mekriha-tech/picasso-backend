"""Shipping quotes panel (issue #102): list, detail, preview, send, decline. Rules live in
app.services.shipping_quotes; every POST needs the admin session and a CSRF token."""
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
from app.services import orders as orders_service
from app.services import shipping_quotes as quotes_service

router = APIRouter()

FILTER_LABELS = {
    "requested": "Waiting for a quote", "quoted": "Quoted", "paid": "Paid",
    "declined": "Declined", "expired": "Expired", "closed": "Closed", "cancelled": "Cancelled by buyer",
    "all": "All",
}


def _to_detail(quote_id: uuid.UUID, key: str, message: str) -> RedirectResponse:
    return RedirectResponse(url=f"/admin/quotes/{quote_id}?{key}={quote(message)}", status_code=303)


def _not_found() -> RedirectResponse:
    return RedirectResponse(
        url="/admin/quotes?error=" + quote(quotes_service.ADMIN_NOT_FOUND), status_code=303
    )


@router.get("/quotes")
async def quotes_list(
    request: Request,
    status: str = "requested",
    page: int = 1,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    status = quotes_service.normalise_filter(status)
    rows, total, pages = await quotes_service.list_quotes(db, status=status, page=page)
    page = min(max(page, 1), pages)
    # The sweep above may have closed some since the router counted them.
    request.state.quotes_open = await quotes_service.pending_count(db)

    def page_url(n: int) -> str:
        return "/admin/quotes?" + urlencode({"status": status, "page": n})

    return templates.TemplateResponse(
        request,
        "quotes_list.html",
        {
            "rows": rows, "total": total, "pages": pages, "page": page, "status": status,
            "filters": [(f, FILTER_LABELS[f]) for f in quotes_service.ADMIN_FILTERS],
            "page_url": page_url, "error": error, "money": orders_service.money,
        },
    )


@router.get("/quotes/{quote_id}")
async def quote_detail(
    request: Request,
    quote_id: uuid.UUID,
    error: str | None = None,
    notice: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    row = await quotes_service.get_detail(db, quote_id)
    if row is None:
        return _not_found()
    request.state.quotes_open = await quotes_service.pending_count(db)
    return templates.TemplateResponse(
        request,
        "quote_detail.html",
        {
            "r": row, "q": row.quote, "a": row.artwork, "error": error, "notice": notice,
            "money": orders_service.money, "max_text": quotes_service.MAX_TEXT,
        },
    )


@router.post("/quotes/{quote_id}/preview", dependencies=[Depends(verify_csrf)])
async def quote_preview(
    request: Request,
    quote_id: uuid.UUID,
    shipping: str = Form(default=""),
    note: str = Form(default=""),
    seen_price: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        row, amount, total, note = await quotes_service.preview(
            db, quote_id, shipping, note, seen_price
        )
    except quotes_service.QuoteError as exc:
        return _to_detail(quote_id, "error", exc.detail)
    return templates.TemplateResponse(
        request,
        "quote_confirm.html",
        {
            "r": row, "q": row.quote, "a": row.artwork, "shipping": amount, "total": total,
            "note": note or "", "seen_price": seen_price, "money": orders_service.money,
        },
    )


@router.post("/quotes/{quote_id}/send", dependencies=[Depends(verify_csrf)])
async def quote_send(
    quote_id: uuid.UUID,
    shipping: str = Form(default=""),
    note: str = Form(default=""),
    seen_price: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        await quotes_service.send_quote(
            db, quote_id, admin, shipping=shipping, note=note, seen_price=seen_price
        )
    except quotes_service.QuoteError as exc:
        return _to_detail(quote_id, "error", exc.detail)
    return _to_detail(quote_id, "notice", "Quote sent to the buyer.")


@router.post("/quotes/{quote_id}/decline", dependencies=[Depends(verify_csrf)])
async def quote_decline(
    quote_id: uuid.UUID,
    reason: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        await quotes_service.decline(db, quote_id, admin, reason)
    except quotes_service.QuoteError as exc:
        return _to_detail(quote_id, "error", exc.detail)
    return _to_detail(quote_id, "notice", "Request declined.")
