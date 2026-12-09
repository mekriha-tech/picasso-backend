"""Razorpay webhook handling (PRD 4.5, issue #72).

The route verifies the signature over the RAW body first; only then is the body parsed here.
Every handled delivery is written to `payment_events` in the same transaction as its effect,
keyed by Razorpay's event id (the `X-Razorpay-Event-Id` header), so a replay is a no-op and an
effect can never be recorded without its event or the reverse.

Payload shapes below follow Razorpay's published webhook docs (payment.captured, order.paid,
payment.failed, refund.processed); they were not checked against live deliveries (no keys yet).

Payloads are never logged and never stored whole: a delivery carries the customer's email, phone
and payment instrument. Only ids, status and amounts are kept.
"""
import hashlib
import json
import logging
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import PaymentEvent
from app.services import orders as orders_service
from app.services.payment_provider import PROVIDER_NAME, paise_int

log = logging.getLogger("app.payments")


class BadWebhookBodyError(Exception):
    """Signed but unreadable. The route answers 400."""


@dataclass(frozen=True)
class WebhookResult:
    status: str  # processed | duplicate | ignored
    outcome: str


def _loads(raw_body: bytes) -> dict:
    try:
        data = json.loads(raw_body, parse_float=Decimal)
    except ValueError as exc:
        raise BadWebhookBodyError("not JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("event"), str):
        raise BadWebhookBodyError("no event")
    return data


def _entity(data: dict, name: str) -> dict:
    payload = data.get("payload")
    section = payload.get(name) if isinstance(payload, dict) else None
    entity = section.get("entity") if isinstance(section, dict) else None
    return entity if isinstance(entity, dict) else {}


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def event_key(event_id_header: str | None, raw_body: bytes) -> str:
    """Razorpay's event id; a hash of the body if the header is missing (same body, same key)."""
    if event_id_header and event_id_header.strip():
        return event_id_header.strip()[:200]
    return "body-sha256:" + hashlib.sha256(raw_body).hexdigest()


async def _handle(db: AsyncSession, data: dict) -> orders_service.SettleResult:
    event = data["event"]
    payment = _entity(data, "payment")
    order = _entity(data, "order")

    if event in ("payment.captured", "order.paid"):
        rzp_order_id = _text(payment.get("order_id")) or _text(order.get("id"))
        rzp_payment_id = _text(payment.get("id"))
        if not rzp_order_id or not rzp_payment_id:
            return orders_service.SettleResult("ignored_incomplete")
        if payment.get("status") not in (None, "captured"):
            return orders_service.SettleResult("ignored_not_captured")
        amount = paise_int(payment.get("amount"))
        if amount is None:
            return orders_service.SettleResult("anomaly_bad_amount")
        return await orders_service.settle_captured_payment(
            db, provider_order_id=rzp_order_id, provider_payment_id=rzp_payment_id,
            amount_paise=amount, currency=str(payment.get("currency")),
            summary={
                "id": rzp_payment_id, "order_id": rzp_order_id, "status": "captured",
                "amount": amount, "currency": str(payment.get("currency")),
                "method": _text(payment.get("method")),
            },
        )
    if event == "payment.failed":
        rzp_order_id = _text(payment.get("order_id"))
        if not rzp_order_id:
            return orders_service.SettleResult("ignored_incomplete")
        return await orders_service.record_failed_payment(db, rzp_order_id)
    if event == "refund.processed":
        refund = _entity(data, "refund")
        rzp_payment_id = _text(refund.get("payment_id")) or _text(payment.get("id"))
        if not rzp_payment_id:
            return orders_service.SettleResult("ignored_incomplete")
        return await orders_service.apply_refund(
            db, provider_payment_id=rzp_payment_id, refund_paise=paise_int(refund.get("amount"))
        )
    return orders_service.SettleResult("ignored_event")


async def process_webhook(db: AsyncSession, *, raw_body: bytes, event_id_header: str | None) -> WebhookResult:
    """Apply one verified delivery. Commits. Raises BadWebhookBodyError for an unreadable body;
    any other exception propagates (the route answers 500 and Razorpay retries)."""
    data = _loads(raw_body)
    key = event_key(event_id_header, raw_body)
    seen = (
        await db.execute(
            select(PaymentEvent.id).where(
                PaymentEvent.provider == PROVIDER_NAME, PaymentEvent.event_id == key
            )
        )
    ).first()
    if seen is not None:
        await db.commit()
        return WebhookResult("duplicate", "duplicate")

    result = await _handle(db, data)
    detail = None
    if result.outcome.startswith("anomaly_") or result.outcome == "needs_refund":
        entity = _entity(data, "payment")
        detail = {
            "payment_id": _text(entity.get("id")), "order_id": _text(entity.get("order_id")),
            "amount": paise_int(entity.get("amount")), "currency": _text(entity.get("currency")),
        }
        log.error("payment anomaly %s on event %s", result.outcome, key)
    db.add(
        PaymentEvent(
            provider=PROVIDER_NAME, event_id=key, event_type=data["event"][:100],
            order_id=result.order.id if result.order is not None else None,
            outcome=result.outcome, detail=detail,
        )
    )
    try:
        await db.commit()
    except IntegrityError:
        # The same event was processed by a concurrent delivery; its effect stands, ours is dropped.
        await db.rollback()
        return WebhookResult("duplicate", "duplicate")
    log.info("webhook %s handled: %s", data["event"], result.outcome)
    status = "ignored" if result.outcome.startswith("ignored") else "processed"
    return WebhookResult(status, result.outcome)
