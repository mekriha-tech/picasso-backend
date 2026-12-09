"""Payment provider webhooks (PRD 4.5). Not for the frontend: Razorpay calls this."""
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.schemas.orders import WebhookAck
from app.services import razorpay_webhook
from app.services.payment_provider import get_webhook_secret, webhook_signature_valid

router = APIRouter()

MAX_BODY_BYTES = 1_000_000


@router.post(
    "/webhooks/payments/razorpay", response_model=WebhookAck,
    responses={
        400: {"description": "Signed but unreadable body"},
        401: {"description": "Missing or invalid X-Razorpay-Signature"},
        413: {"description": "Body too large"},
        503: {"description": "RAZORPAY_WEBHOOK_SECRET is not set"},
    },
)
async def razorpay_webhook_route(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None),
    x_razorpay_event_id: str | None = Header(default=None),
    secret: str | None = Depends(get_webhook_secret),
    db: AsyncSession = Depends(get_db),
):
    if secret is None:
        raise HTTPException(503, detail="Payments are not available yet")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(413, detail="Body too large")
    raw_body = await request.body()  # the exact bytes Razorpay signed
    if len(raw_body) > MAX_BODY_BYTES:
        raise HTTPException(413, detail="Body too large")
    if not webhook_signature_valid(secret, raw_body, x_razorpay_signature):
        raise HTTPException(401, detail="Invalid signature")
    try:
        result = await razorpay_webhook.process_webhook(
            db, raw_body=raw_body, event_id_header=x_razorpay_event_id
        )
    except razorpay_webhook.BadWebhookBodyError:
        raise HTTPException(400, detail="Unreadable webhook body")
    return {"status": result.status, "outcome": result.outcome}
