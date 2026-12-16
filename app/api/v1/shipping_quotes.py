"""Overseas shipping quotes for the buyer (issue #102). Thin: auth, service call, error mapping."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.orders import PurchaseOut
from app.schemas.shipping_quote import (
    QuoteOrderIn, ShippingQuoteIn, ShippingQuoteOut, ShippingQuotePage,
)
from app.services import orders as orders_service
from app.services import shipping_quotes as quotes_service
from app.services.payment_provider import PaymentProvider, get_payment_provider


def _no_store(response: Response) -> None:
    # Per-user data: never stored by a shared cache.
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/me/shipping-quotes", dependencies=[Depends(_no_store)])


def _http(exc: quotes_service.QuoteError) -> HTTPException:
    return HTTPException(exc.status_code, detail=exc.detail)


@router.post(
    "", response_model=ShippingQuoteOut, status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "The same open request already exists"},
        403: {"description": "Own artwork"}, 404: {"description": "Artwork not found"},
        409: {"description": "Not available, not for sale, already open, or too many open"},
    },
)
async def request_shipping_quote(
    payload: ShippingQuoteIn,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        quote, created = await quotes_service.request_quote(
            db, user_id=user.id, artwork_id=payload.artwork_id, name=payload.shipping_name,
            phone=payload.shipping_phone, address=payload.address.model_dump(),
        )
    except quotes_service.QuoteError as exc:
        raise _http(exc)
    if not created:
        response.status_code = 200
    return quote


@router.get("", response_model=ShippingQuotePage, responses={400: {"description": "Invalid cursor"}})
async def list_my_shipping_quotes(
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor = await quotes_service.list_for_user(
            db, user.id, limit=limit, cursor=cursor
        )
    except quotes_service.QuoteError as exc:
        raise _http(exc)
    return {"items": items, "next_cursor": next_cursor}


@router.post(
    "/{quote_id}/cancel", response_model=ShippingQuoteOut,
    responses={
        404: {"description": "Quote not found"},
        409: {"description": "Already finished, or its order is awaiting payment"},
    },
)
async def cancel_shipping_quote(
    quote_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await quotes_service.cancel_quote(db, user_id=user.id, quote_id=quote_id)
    except quotes_service.QuoteError as exc:
        raise _http(exc)


@router.post(
    "/{quote_id}/order", response_model=PurchaseOut, status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Existing pending order returned"},
        400: {"description": "Duties not accepted"}, 403: {"description": "Own artwork"},
        404: {"description": "Quote not found"},
        409: {"description": "The quote cannot be paid now"},
        502: {"description": "Payment provider refused"},
        503: {"description": "Payments unavailable"},
    },
)
async def order_shipping_quote(
    quote_id: uuid.UUID,
    payload: QuoteOrderIn,
    response: Response,
    user: User = Depends(get_current_user),
    provider: PaymentProvider | None = Depends(get_payment_provider),
    db: AsyncSession = Depends(get_db),
):
    if provider is None:
        raise HTTPException(503, detail=orders_service.PAYMENTS_UNAVAILABLE)
    try:
        result, checkout = await quotes_service.order_quote(
            db, user_id=user.id, quote_id=quote_id, accept_duties=payload.accept_duties,
            provider=provider,
        )
    except quotes_service.QuoteError as exc:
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
