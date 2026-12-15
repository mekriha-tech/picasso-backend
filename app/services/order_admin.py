"""Admin reads for the orders panel: filtered list, detail, CSV rows, nav counts (issue #73).

State changes are not here: fulfil and cancel are `orders.fulfil_order` / `cancel_pending_order`.
"""
import csv
import io
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.order import Order, OrderStatus, Payment, PaymentEvent, PaymentStatus
from app.models.user import User
from app.services import orders as orders_service

PAGE_SIZE = 25
NEEDS_REFUND = "needs_refund"
STATUS_FILTERS = (
    "all", "pending_payment", "paid", "fulfilled", "cancelled", "refunded", NEEDS_REFUND,
)
FILTER_LABELS = {
    "all": "All", "pending_payment": "Awaiting payment", "paid": "Paid, to ship",
    "fulfilled": "Fulfilled", "cancelled": "Cancelled", "refunded": "Refunded",
    NEEDS_REFUND: "Paid, needs refund",
}
CSV_COLUMNS = (
    "Order number", "Date", "Artwork", "Artist", "Buyer name", "Buyer email", "Phone",
    "Shipping address", "Amount", "Currency", "Status", "Razorpay payment id",
    "Shipping amount", "Country",
)
REASON_CANCELLED_CAPTURED = "Payment captured on a cancelled order"
REASON_ANOMALY = "Payment anomaly (amount, currency or duplicate payment)"


@dataclass
class OrderRow:
    order: Order
    artwork: Artwork
    artist_name: str
    artist_email: str
    buyer_name: str
    buyer_email: str
    payment: Payment | None
    refund_reasons: list[str]

    @property
    def needs_refund(self) -> bool:
        return bool(self.refund_reasons)


def normalise_filter(value: str | None) -> str:
    return value if value in STATUS_FILTERS else "all"


def format_address(address: dict | None) -> str:
    """One line: 'line1, line2, city, state pincode, country' (overseas: postal_code). Tolerates
    missing keys."""
    a = address or {}
    code = a.get("pincode") or a.get("postal_code")
    place = " ".join(p for p in (str(a.get("state") or "").strip(), str(code or "").strip()) if p)
    parts = [a.get("line1"), a.get("line2"), a.get("city"), place, a.get("country")]
    return ", ".join(str(p).strip() for p in parts if p and str(p).strip())


def _anomaly_order_ids():
    return select(PaymentEvent.order_id).where(
        PaymentEvent.order_id.is_not(None), PaymentEvent.outcome.startswith("anomaly_", autoescape=True)
    )


def _needs_refund_filter():
    return or_(
        orders_service.needs_refund_clause(),
        (Order.status != OrderStatus.refunded) & Order.id.in_(_anomaly_order_ids()),
    )


def _base_query():
    artist_user = aliased(User)
    buyer = aliased(User)
    query = (
        select(Order, Artwork, ArtistProfile.display_name, artist_user.email, buyer.full_name,
               buyer.email, Payment)
        .join(Artwork, Artwork.id == Order.artwork_id)
        .join(ArtistProfile, ArtistProfile.id == Order.artist_id)
        .join(artist_user, artist_user.id == ArtistProfile.user_id)
        .join(buyer, buyer.id == Order.buyer_id)
        .outerjoin(Payment, Payment.order_id == Order.id)
    )
    return query, buyer


def _apply_filter(query, status: str):
    if status == NEEDS_REFUND:
        return query.where(_needs_refund_filter())
    if status != "all":
        return query.where(Order.status == OrderStatus(status))
    return query


async def _anomalous(db: AsyncSession, order_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not order_ids:
        return set()
    rows = await db.execute(
        _anomaly_order_ids().where(PaymentEvent.order_id.in_(order_ids))
    )
    return {r[0] for r in rows.all()}


def refund_reasons(order: Order, payment: Payment | None, anomalous: bool) -> list[str]:
    reasons = []
    if (
        order.status == OrderStatus.cancelled and payment is not None
        and payment.status == PaymentStatus.captured
    ):
        reasons.append(REASON_CANCELLED_CAPTURED)
    if anomalous and order.status != OrderStatus.refunded:
        reasons.append(REASON_ANOMALY)
    return reasons


async def _rows(db: AsyncSession, raw) -> list[OrderRow]:
    anomalous = await _anomalous(db, [r[0].id for r in raw])
    return [
        OrderRow(o, art, artist, artist_email, buyer_name, buyer_email, pay,
                 refund_reasons(o, pay, o.id in anomalous))
        for o, art, artist, artist_email, buyer_name, buyer_email, pay in raw
    ]


async def list_orders(
    db: AsyncSession, *, status: str = "all", page: int = 1
) -> tuple[list[OrderRow], int, int]:
    """(rows, total, pages), newest first."""
    status = normalise_filter(status)
    query, _ = _base_query()
    query = _apply_filter(query, status)
    total = (
        await db.execute(select(func.count()).select_from(query.with_only_columns(Order.id).subquery()))
    ).scalar_one()
    pages = max(math.ceil(total / PAGE_SIZE), 1)
    page = min(max(page, 1), pages)
    raw = (
        await db.execute(
            query.order_by(Order.created_at.desc(), Order.id)
            .limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
        )
    ).all()
    return await _rows(db, raw), total, pages


async def all_orders(db: AsyncSession, *, status: str = "all") -> list[OrderRow]:
    query, _ = _base_query()
    raw = (
        await db.execute(_apply_filter(query, normalise_filter(status)).order_by(Order.created_at.desc(), Order.id))
    ).all()
    return await _rows(db, raw)


@dataclass
class OrderDetail:
    row: OrderRow
    events: list[PaymentEvent]
    audit: list[AdminAuditLog]


async def get_detail(db: AsyncSession, order_id: uuid.UUID) -> OrderDetail | None:
    query, _ = _base_query()
    raw = (await db.execute(query.where(Order.id == order_id))).all()
    if not raw:
        return None
    row = (await _rows(db, raw))[0]
    events = (
        await db.execute(
            select(PaymentEvent).where(PaymentEvent.order_id == order_id)
            .order_by(PaymentEvent.created_at)
        )
    ).scalars().all()
    audit = (
        await db.execute(
            select(AdminAuditLog).where(
                AdminAuditLog.artwork_id == row.order.artwork_id,
                AdminAuditLog.action.startswith("order_", autoescape=True),
            ).order_by(AdminAuditLog.created_at)
        )
    ).scalars().all()
    return OrderDetail(row, list(events), list(audit))


async def unlinked_anomalies(db: AsyncSession) -> list[PaymentEvent]:
    """Anomalous events that matched no order (for example a refund for an unknown payment)."""
    rows = await db.execute(
        select(PaymentEvent).where(
            PaymentEvent.order_id.is_(None), PaymentEvent.outcome.startswith("anomaly_", autoescape=True)
        ).order_by(PaymentEvent.created_at.desc()).limit(50)
    )
    return list(rows.scalars())


async def attention_count(db: AsyncSession) -> int:
    """Orders the owner has to act on: paid and not yet shipped, plus those needing a refund."""
    query = select(func.count()).select_from(Order).outerjoin(Payment, Payment.order_id == Order.id).where(
        or_(Order.status == OrderStatus.paid, _needs_refund_filter())
    )
    return (await db.execute(query)).scalar_one()


# ---- CSV ----

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def csv_safe(value) -> str:
    """Neutralise spreadsheet formulas: a cell starting with = + - @ tab CR or LF gets a leading
    apostrophe, which Excel and Sheets show as plain text. Buyers control name and address."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


_PLAIN_PHONE = re.compile(r"\+?\d{6,15}")


def phone_cell(value: str | None) -> str:
    """Phones are stored as '+' and digits only, which is not a formula, so keep them readable
    (and dialable). Anything else in that field is treated like any other buyer text."""
    return value if value and _PLAIN_PHONE.fullmatch(value) else csv_safe(value)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def orders_csv(rows: list[OrderRow]) -> str:
    """UTF-8 with a BOM so Excel opens it correctly. Amounts are plain strings."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for r in rows:
        o = r.order
        cells = [csv_safe(v) for v in (
            o.order_number, _iso(o.created_at), r.artwork.title, r.artist_name,
            o.shipping_name or r.buyer_name, r.buyer_email, None,
            format_address(o.shipping_address), orders_service.money(o.amount),
            orders_service.CURRENCY, o.status.value,
            r.payment.provider_payment_id if r.payment else "",
            orders_service.money(o.shipping_amount), o.shipping_country,
        )]
        cells[6] = phone_cell(o.shipping_phone)
        writer.writerow(cells)
    return "\ufeff" + out.getvalue()
