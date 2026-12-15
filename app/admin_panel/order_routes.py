"""Orders panel (issue #73): list, detail, fulfil, cancel, CSV. Rules live in
app.services.orders / order_admin; every POST needs the admin session and a CSRF token."""
import logging
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.user import User
from app.services import order_admin
from app.services import orders as orders_service
from app.services import questions as questions_service
from app.services import shipping_quotes as quotes_service

router = APIRouter()
log = logging.getLogger(__name__)

ACTIONS = {
    "fulfil": (
        "Mark fulfilled",
        "Confirms the work has been shipped. The order moves from paid to fulfilled.",
    ),
    "cancel": (
        "Cancel order",
        "Cancels this unpaid order and releases the artwork back to published so someone else can buy it.",
    ),
}
NOTICES = {"fulfil": "Order marked fulfilled.", "cancel": "Order cancelled; the artwork is available again."}


async def load_nav_counts(
    request: Request,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Fills the badges on the nav's Orders, Questions and Shipping quotes links. A failure here must never break
    a page."""
    try:
        request.state.orders_attention = await order_admin.attention_count(db)
    except Exception:  # noqa: BLE001
        log.exception("could not count orders needing attention")
        request.state.orders_attention = None
    try:
        request.state.questions_open = await questions_service.open_count(db)
    except Exception:  # noqa: BLE001
        log.exception("could not count open questions")
        request.state.questions_open = None
    try:
        request.state.quotes_open = await quotes_service.pending_count(db)
    except Exception:  # noqa: BLE001
        log.exception("could not count waiting shipping quotes")
        request.state.quotes_open = None


def _detail_url(order_id: uuid.UUID, *, error: str | None = None, notice: str | None = None) -> str:
    url = f"/admin/orders/{order_id}"
    if error:
        url += f"?error={quote(error)}"
    elif notice:
        url += f"?notice={quote(notice)}"
    return url


@router.get("/orders")
async def orders_list(
    request: Request,
    status: str = "all",
    page: int = 1,
    notice: str | None = None,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    status = order_admin.normalise_filter(status)
    rows, total, pages = await order_admin.list_orders(db, status=status, page=page)
    page = min(max(page, 1), pages)
    unlinked = await order_admin.unlinked_anomalies(db) if status == order_admin.NEEDS_REFUND else []

    def page_url(n: int) -> str:
        return "/admin/orders?" + urlencode({"status": status, "page": n})

    return templates.TemplateResponse(
        request,
        "orders_list.html",
        {
            "rows": rows, "total": total, "pages": pages, "page": page, "status": status,
            "filters": [(f, order_admin.FILTER_LABELS[f]) for f in order_admin.STATUS_FILTERS],
            "page_url": page_url, "notice": notice, "error": error, "unlinked": unlinked,
            "format_address": order_admin.format_address, "money": orders_service.money,
            "NEEDS_REFUND": order_admin.NEEDS_REFUND,
        },
    )


@router.get("/orders/export.csv")
async def orders_export(
    status: str = "all",
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    status = order_admin.normalise_filter(status)
    rows = await order_admin.all_orders(db, status=status)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Response(
        content=order_admin.orders_csv(rows).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="orders-{status}-{stamp}.csv"'},
    )


@router.get("/orders/{order_id}")
async def order_detail(
    request: Request,
    order_id: uuid.UUID,
    notice: str | None = None,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    detail = await order_admin.get_detail(db, order_id)
    if detail is None:
        return RedirectResponse(url="/admin/orders?error=" + quote("Order not found."), status_code=303)
    return templates.TemplateResponse(
        request,
        "order_detail.html",
        {
            "detail": detail, "r": detail.row, "o": detail.row.order, "notice": notice,
            "error": error, "format_address": order_admin.format_address,
            "money": orders_service.money, "artwork_amount": orders_service.artwork_amount,
        },
    )


@router.get("/orders/{order_id}/confirm/{action}")
async def order_action_confirm(
    request: Request,
    order_id: uuid.UUID,
    action: str,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    detail = await order_admin.get_detail(db, order_id)
    if detail is None or action not in ACTIONS:
        return RedirectResponse(url="/admin/orders?error=" + quote("Order not found."), status_code=303)
    label, consequence = ACTIONS[action]
    return templates.TemplateResponse(
        request,
        "order_confirm.html",
        {"r": detail.row, "o": detail.row.order, "action": action, "label": label,
         "consequence": consequence, "money": orders_service.money},
    )


@router.post("/orders/{order_id}/{action}", dependencies=[Depends(verify_csrf)])
async def order_action(
    order_id: uuid.UUID,
    action: str,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    if action not in ACTIONS:
        return RedirectResponse(url="/admin/orders?error=" + quote("Unknown action."), status_code=303)
    try:
        if action == "fulfil":
            await orders_service.fulfil_order(db, order_id, actor=admin)
        else:
            await orders_service.cancel_pending_order(db, order_id, actor=admin)
    except orders_service.OrderError as exc:
        return RedirectResponse(url=_detail_url(order_id, error=exc.detail), status_code=303)
    return RedirectResponse(url=_detail_url(order_id, notice=NOTICES[action]), status_code=303)
