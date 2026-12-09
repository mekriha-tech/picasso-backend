"""Checkout and orders (PRD 4.4, 4.5, 4.7). Thin: auth, service call, error mapping."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApprovedArtist, get_current_user, require_approved_artist
from app.db.session import get_db
from app.models.user import User
from app.schemas.orders import (
    OrderOut, OrderPage, PayOut, PayRequest, PurchaseOut, PurchaseRequest, StudioOrderPage,
)
from app.services import orders as orders_service
from app.services.payment_provider import PaymentProvider, get_payment_provider

router = APIRouter()

_FAILURES = {
    400: "Bad request",
    403: "Forbidden",
    404: "Not found",
    409: "Conflict",
    502: "Payment provider refused",
    503: "Payments unavailable",
}


def _http(exc: orders_service.OrderError) -> HTTPException:
    return HTTPException(exc.status_code, detail=exc.detail)


@router.post(
    "/artworks/{artwork_id}/purchase", response_model=PurchaseOut, status_code=201,
    responses={k: {"description": v} for k, v in _FAILURES.items()} | {200: {"description": "Existing pending order returned"}},
)
async def purchase_artwork(
    artwork_id: uuid.UUID,
    payload: PurchaseRequest,
    response: Response,
    user: User = Depends(get_current_user),
    provider: PaymentProvider | None = Depends(get_payment_provider),
    db: AsyncSession = Depends(get_db),
):
    if provider is None:
        raise HTTPException(503, detail=orders_service.PAYMENTS_UNAVAILABLE)
    details = orders_service.ShippingDetails(
        name=payload.shipping_name, phone=payload.shipping_phone,
        address=payload.shipping_address.model_dump(),
    )
    try:
        result, checkout = await orders_service.purchase_artwork(
            db, user=user, artwork_id=artwork_id, details=details, provider=provider
        )
    except orders_service.OrderError as exc:
        raise _http(exc)
    if not result.created:
        response.status_code = 200
    return {
        "order": await orders_service.checkout_view(db, result),
        "razorpay": {
            "key_id": checkout.key_id, "order_id": checkout.order_id,
            "amount": checkout.amount, "currency": checkout.currency,
        },
    }


@router.post(
    "/orders/{order_id}/pay", response_model=PayOut,
    responses={k: {"description": v} for k, v in _FAILURES.items()} | {202: {"description": "Not settled yet; the webhook will finish it"}},
)
async def pay_order(
    order_id: uuid.UUID,
    payload: PayRequest,
    response: Response,
    user: User = Depends(get_current_user),
    provider: PaymentProvider | None = Depends(get_payment_provider),
    db: AsyncSession = Depends(get_db),
):
    if provider is None:
        raise HTTPException(503, detail=orders_service.PAYMENTS_UNAVAILABLE)
    try:
        await orders_service.confirm_payment(
            db, user=user, order_id=order_id,
            razorpay_payment_id=payload.razorpay_payment_id,
            razorpay_order_id=payload.razorpay_order_id,
            razorpay_signature=payload.razorpay_signature, provider=provider,
        )
    except orders_service.OrderError as exc:
        raise _http(exc)
    view = await orders_service.get_buyer_order(db, user, order_id, lazy_expire=False)
    settled = view["status"] in ("paid", "fulfilled")
    if not settled:
        response.status_code = 202
    return {"order": view, "state": "paid" if settled else "pending"}


@router.get("/me/orders", response_model=OrderPage)
async def list_my_orders(
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor = await orders_service.list_buyer_orders(db, user, limit=limit, cursor=cursor)
    except orders_service.OrderError as exc:
        raise _http(exc)
    return {"items": items, "next_cursor": next_cursor}


@router.get("/me/orders/{order_id}", response_model=OrderOut)
async def get_my_order(
    order_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    view = await orders_service.get_buyer_order(db, user, order_id)
    if view is None:
        raise HTTPException(404, detail=orders_service.ORDER_NOT_FOUND)
    return view


@router.get("/studio/orders", response_model=StudioOrderPage)
async def list_studio_orders(
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor = await orders_service.list_artist_orders(
            db, artist.profile.id, limit=limit, cursor=cursor
        )
    except orders_service.OrderError as exc:
        raise _http(exc)
    return {"items": items, "next_cursor": next_cursor}
