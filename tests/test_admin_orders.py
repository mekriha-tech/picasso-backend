"""Admin orders panel (issue #73): list, filters, detail, fulfil, cancel, needs-refund, CSV,
CSRF, escaping, audit. Built on the checkout harness in tests/test_orders.py."""
import csv
import io
import re
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.admin_panel.auth import get_session_admin_user
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artwork import ArtworkStatus
from app.models.order import Order, OrderStatus, Payment, PaymentEvent, PaymentStatus
from app.models.user import User
from app.services import artworks as artworks_service
from app.services import order_admin
from tests.test_orders import BODY, Env, env  # noqa: F401  (fixture)


class Panel:
    def __init__(self, env: Env):
        self.env = env
        self.c = env.c
        self.admin = User(id=uuid.uuid4(), email="admin@picasso.test", full_name="Admin", is_admin=True)
        env.add(self.admin)
        app.dependency_overrides[get_session_admin_user] = lambda: self.admin
        self._n = 0

    def token(self):
        page = self.c.get("/admin/orders").text
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def post(self, path, csrf=True, **data):
        if csrf:
            data["csrf_token"] = self.token()
        return self.c.post(path, data=data, follow_redirects=False)

    def pending(self, **work):
        self._n += 1
        uid, aid, oid, rzp = self.env.start(**work)
        return uid, aid, oid, rzp

    def paid(self, **work):
        uid, aid, oid, rzp = self.pending(**work)
        pay = self.env.capture_at_provider(rzp, 1600010, pay_id=f"pay_T{self._n}")
        assert self.env.pay(oid, uid, rzp, pay).status_code == 200
        return uid, aid, oid, pay

    def db(self, fn):
        async def go():
            async with self.env.h.session() as s:
                r = await fn(s)
                await s.commit()
                return r

        return self.env.h.run(go())

    def set_order(self, oid, **values):
        self.db(lambda s: s.execute(update(Order).where(Order.id == oid).values(**values)))

    def set_payment(self, oid, **values):
        self.db(lambda s: s.execute(update(Payment).where(Payment.order_id == oid).values(**values)))

    def cancelled_but_captured(self, **work):
        uid, aid, oid, rzp = self.pending(**work)
        self.set_order(oid, status=OrderStatus.cancelled)
        self.set_payment(oid, status=PaymentStatus.captured, provider_payment_id="pay_LATE")
        return oid

    def audit(self, aid):
        async def go(s):
            return list((await s.execute(
                select(AdminAuditLog).where(AdminAuditLog.artwork_id == aid))).scalars())

        return self.db(go)


@pytest.fixture
def panel(env):
    return Panel(env)


def numbers(html):
    return re.findall(r"CNV-\d{4}-[A-Z0-9]+", html)


# ---------------------------------------------------------------- access

def test_logged_out_is_sent_to_login(env):
    for path in ("/admin/orders", "/admin/orders/export.csv", f"/admin/orders/{uuid.uuid4()}"):
        r = env.c.get(path, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/admin/login")


def test_logged_out_cannot_post(env):
    uid, aid, oid, _ = env.start()
    r = env.c.post(f"/admin/orders/{oid}/cancel", data={}, follow_redirects=False)
    assert r.status_code in (303, 403)
    assert env.order(oid).status == OrderStatus.pending_payment


def test_posts_need_a_csrf_token(panel):
    _, aid, oid, _ = panel.pending()
    assert panel.post(f"/admin/orders/{oid}/cancel", csrf=False).status_code == 403
    r = panel.c.post(f"/admin/orders/{oid}/cancel", data={"csrf_token": "wrong"}, follow_redirects=False)
    assert r.status_code == 403
    assert panel.env.order(oid).status == OrderStatus.pending_payment
    _, _, paid_oid, _ = panel.paid()
    assert panel.post(f"/admin/orders/{paid_oid}/fulfil", csrf=False).status_code == 403
    assert panel.env.order(paid_oid).status == OrderStatus.paid


# ---------------------------------------------------------------- list

def test_list_shows_what_is_needed_to_ship_and_pay(panel):
    uid, aid, oid, pay = panel.paid()
    html = panel.c.get("/admin/orders").text
    order = panel.env.order(oid)
    for needle in (order.order_number, "Niyantran", f"/admin/artworks/{aid}/edit", "Elena Frost",
                   "Asha Rao", "+919876543210", "12 MG Road", "Flat 4", "Pune", "Maharashtra",
                   "411001", "16000.10", "paid", pay, f"/admin/orders/{oid}"):
        assert needle in html, needle
    assert "@a.test" in html  # the artist's email, to pay them
    assert "@b.test" in html  # the buyer's account email


def test_list_filters_by_status(panel):
    _, _, pending, _ = panel.pending()
    _, _, paid, _ = panel.paid()
    n = lambda oid: panel.env.order(oid).order_number
    all_html = panel.c.get("/admin/orders").text
    assert n(pending) in all_html and n(paid) in all_html
    only_paid = panel.c.get("/admin/orders?status=paid").text
    assert n(paid) in only_paid and n(pending) not in only_paid
    only_pending = panel.c.get("/admin/orders?status=pending_payment").text
    assert n(pending) in only_pending and n(paid) not in only_pending
    assert n(paid) in panel.c.get("/admin/orders?status=bogus").text  # unknown value: no filter
    assert "No orders match" in panel.c.get("/admin/orders?status=refunded").text


def test_list_paginates(panel):
    for _ in range(order_admin.PAGE_SIZE + 2):
        panel.pending()
    first = numbers(panel.c.get("/admin/orders").text)
    second = numbers(panel.c.get("/admin/orders?page=2").text)
    assert len(set(first)) == order_admin.PAGE_SIZE and len(set(second)) == 2
    assert not set(first) & set(second)
    assert "Page 2 of 2" in panel.c.get("/admin/orders?page=2").text
    assert "Page 2 of 2" in panel.c.get("/admin/orders?page=99").text  # clamped


def test_nav_badge_counts_orders_needing_attention(panel):
    assert 'href="/admin/orders">Orders</a>' in panel.c.get("/admin/users").text
    panel.paid()
    panel.cancelled_but_captured()
    panel.pending()  # does not count
    assert 'href="/admin/orders">Orders <span class="badge">2</span></a>' in panel.c.get("/admin/users").text


# ---------------------------------------------------------------- detail

def test_detail_shows_buyer_address_payment_and_timeline(panel):
    uid, aid, oid, pay = panel.paid()
    panel.db(lambda s: s.merge(PaymentEvent(
        provider="razorpay", event_id="evt_x", event_type="payment.captured", order_id=oid,
        outcome="paid")))
    html = panel.c.get(f"/admin/orders/{oid}").text
    order = panel.env.order(oid)
    for needle in (order.order_number, "Asha Rao", "+919876543210", "12 MG Road", "411001",
                   "Niyantran", "Elena Frost", "16000.10", "captured", pay, "order_FAKE",
                   "Created", "Paid", "payment.captured", "Mark fulfilled"):
        assert needle in html, needle
    assert "Cancel order" not in html


def test_detail_of_unknown_order_goes_back_to_the_list(panel):
    r = panel.c.get(f"/admin/orders/{uuid.uuid4()}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/orders?error=")


# ---------------------------------------------------------------- fulfil

def test_fulfil_marks_paid_order_and_audits(panel):
    _, aid, oid, _ = panel.paid()
    page = panel.c.get(f"/admin/orders/{oid}/confirm/fulfil").text
    assert "Mark fulfilled" in page and f'action="/admin/orders/{oid}/fulfil"' in page
    r = panel.post(f"/admin/orders/{oid}/fulfil")
    assert r.status_code == 303 and "notice=" in r.headers["location"]
    order = panel.env.order(oid)
    assert order.status == OrderStatus.fulfilled and order.fulfilled_at is not None
    rows = panel.audit(aid)
    assert [(a.action, a.actor_email) for a in rows] == [("order_fulfilled", "admin@picasso.test")]
    assert rows[0].target_user_id == panel.env.artist_uid
    assert "order_fulfilled" in panel.c.get(f"/admin/orders/{oid}").text


def test_cannot_fulfil_an_unpaid_order(panel):
    _, aid, oid, _ = panel.pending()
    r = panel.post(f"/admin/orders/{oid}/fulfil")
    assert r.status_code == 303
    assert panel.env.order(oid).status == OrderStatus.pending_payment
    assert "Only a paid order can be marked fulfilled" in panel.c.get(r.headers["location"]).text
    assert panel.audit(aid) == []


def test_cannot_fulfil_twice(panel):
    _, aid, oid, _ = panel.paid()
    panel.post(f"/admin/orders/{oid}/fulfil")
    panel.post(f"/admin/orders/{oid}/fulfil")
    assert len(panel.audit(aid)) == 1


# ---------------------------------------------------------------- cancel

def test_cancel_pending_order_releases_artwork_and_audits(panel):
    _, aid, oid, _ = panel.pending()
    assert panel.env.artwork(aid).status == ArtworkStatus.reserved
    page = panel.c.get(f"/admin/orders/{oid}/confirm/cancel").text
    assert "releases the artwork" in page
    r = panel.post(f"/admin/orders/{oid}/cancel")
    assert r.status_code == 303 and "notice=" in r.headers["location"]
    assert panel.env.order(oid).status == OrderStatus.cancelled
    assert panel.env.artwork(aid).status == ArtworkStatus.published
    assert [a.action for a in panel.audit(aid)] == ["order_cancelled"]


def test_cannot_cancel_a_paid_order(panel):
    _, aid, oid, _ = panel.paid()
    r = panel.post(f"/admin/orders/{oid}/cancel")
    assert r.status_code == 303
    assert panel.env.order(oid).status == OrderStatus.paid
    assert panel.env.artwork(aid).status == ArtworkStatus.sold
    assert "Only an order awaiting payment can be cancelled" in panel.c.get(r.headers["location"]).text
    assert panel.audit(aid) == []


def test_unknown_action_is_refused(panel):
    _, _, oid, _ = panel.pending()
    r = panel.post(f"/admin/orders/{oid}/refund")
    assert r.status_code == 303 and "error=" in r.headers["location"]


# ---------------------------------------------------------------- hand edits of a reserved work

def test_admin_cannot_change_status_of_a_work_held_by_a_pending_order(panel):
    _, aid, oid, _ = panel.pending()
    r = panel.post(f"/admin/artworks/{aid}/status", new_status="unlisted")
    assert r.status_code == 303
    assert "Cancel the pending order first" in panel.c.get(r.headers["location"]).text
    assert panel.env.artwork(aid).status == ArtworkStatus.reserved
    assert panel.env.order(oid).status == OrderStatus.pending_payment
    # after cancelling, the work is free to move
    panel.post(f"/admin/orders/{oid}/cancel")
    panel.post(f"/admin/artworks/{aid}/status", new_status="unlisted")
    assert panel.env.artwork(aid).status == ArtworkStatus.unlisted


def test_json_admin_patch_is_refused_the_same_way(panel):
    _, aid, _, _ = panel.pending()
    from app.api.v1.admin import get_current_admin_user
    app.dependency_overrides[get_current_admin_user] = lambda: panel.admin
    r = panel.c.patch(f"/api/v1/admin/artworks/{aid}", json={"status": "unlisted"})
    assert r.status_code == 409 and "Cancel the pending order first" in r.json()["detail"]


# ---------------------------------------------------------------- needs refund

def test_needs_refund_view_and_flag(panel):
    _, _, normal, _ = panel.paid()
    flagged = panel.cancelled_but_captured()
    anomalous = panel.pending()[2]
    panel.db(lambda s: s.merge(PaymentEvent(
        provider="razorpay", event_id="evt_a", event_type="payment.captured", order_id=anomalous,
        outcome="anomaly_amount_mismatch", detail={"amount": 1})))
    panel.db(lambda s: s.merge(PaymentEvent(
        provider="razorpay", event_id="evt_u", event_type="refund.processed", order_id=None,
        outcome="anomaly_unknown_refund", detail={"payment_id": "pay_unknown"})))
    n = lambda oid: panel.env.order(oid).order_number
    html = panel.c.get("/admin/orders?status=needs_refund").text
    assert n(flagged) in html and n(anomalous) in html and n(normal) not in html
    assert "Razorpay dashboard" in html and "refund.processed" in html
    assert "pay_unknown" in html  # the event that matched no order
    assert "needs refund" in panel.c.get("/admin/orders").text
    detail = panel.c.get(f"/admin/orders/{flagged}").text
    assert "Paid, needs refund" in detail and "pay_LATE" in detail and "Razorpay dashboard" in detail
    assert "anomaly_amount_mismatch" in panel.c.get(f"/admin/orders/{anomalous}").text
    assert "Paid, needs refund" not in panel.c.get(f"/admin/orders/{normal}").text


def test_refunded_order_leaves_the_needs_refund_view(panel):
    oid = panel.cancelled_but_captured()
    panel.set_payment(oid, status=PaymentStatus.refunded)
    panel.set_order(oid, status=OrderStatus.refunded)
    number = panel.env.order(oid).order_number
    assert number not in panel.c.get("/admin/orders?status=needs_refund").text
    assert number in panel.c.get("/admin/orders?status=refunded").text


# ---------------------------------------------------------------- CSV

def parse(response):
    assert response.content.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))


def test_csv_columns_content_and_headers(panel):
    _, aid, oid, pay = panel.paid()
    r = panel.c.get("/admin/orders/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert re.fullmatch(r'attachment; filename="orders-all-\d{8}\.csv"', r.headers["content-disposition"])
    rows = parse(r)
    assert rows[0] == ["Order number", "Date", "Artwork", "Artist", "Buyer name", "Buyer email",
                       "Phone", "Shipping address", "Amount", "Currency", "Status",
                       "Razorpay payment id", "Shipping amount", "Country"]
    row = dict(zip(rows[0], rows[1]))
    order = panel.env.order(oid)
    assert row["Order number"] == order.order_number and row["Artwork"] == "Niyantran"
    assert row["Artist"] == "Elena Frost" and row["Buyer name"] == "Asha Rao"
    assert row["Buyer email"].endswith("@b.test") and row["Phone"] == "+919876543210"
    assert row["Shipping address"] == "12 MG Road, Flat 4, Pune, Maharashtra 411001, IN"
    assert (row["Amount"], row["Currency"], row["Status"]) == ("16000.10", "INR", "paid")
    assert row["Razorpay payment id"] == pay and row["Date"].endswith("+00:00")


def test_csv_respects_the_filter(panel):
    _, _, pending, _ = panel.pending()
    _, _, paid, _ = panel.paid()
    rows = parse(panel.c.get("/admin/orders/export.csv?status=paid"))
    assert [r[0] for r in rows[1:]] == [panel.env.order(paid).order_number]
    assert len(parse(panel.c.get("/admin/orders/export.csv"))) == 3
    assert 'filename="orders-paid-' in panel.c.get("/admin/orders/export.csv?status=paid").headers["content-disposition"]


@pytest.mark.parametrize("value", ["=HYPERLINK(\"http://evil\",\"x\")", "+1+1", "-2+3", "@SUM(A1)",
                                   "\tcmd", "\rcmd", "\n=1+1"])
def test_csv_neutralises_formulas_in_buyer_text(panel, value):
    _, aid, oid, _ = panel.paid()
    panel.set_order(oid, shipping_name=value, shipping_address={"line1": value, "city": "Pune"})
    rows = parse(panel.c.get("/admin/orders/export.csv"))
    cells = dict(zip(rows[0], rows[1]))
    assert cells["Buyer name"] == "'" + value
    # a leading tab/CR/LF is stripped when the address is joined; the rest is prefixed
    assert cells["Shipping address"][0] not in "=+-@\t\r\n"


def test_csv_phone_stays_readable_unless_it_is_not_a_plain_number(panel):
    _, _, oid, _ = panel.paid()
    assert dict(zip(*parse(panel.c.get("/admin/orders/export.csv"))[:2]))["Phone"] == "+919876543210"
    panel.set_order(oid, shipping_phone="+1+1")
    assert dict(zip(*parse(panel.c.get("/admin/orders/export.csv"))[:2]))["Phone"] == "'+1+1"


def test_csv_safe_leaves_ordinary_text_and_amounts_alone():
    assert order_admin.csv_safe("Asha Rao") == "Asha Rao"
    assert order_admin.csv_safe("16000.10") == "16000.10"
    assert order_admin.csv_safe(None) == ""
    assert order_admin.csv_safe("a=b") == "a=b"


# ---------------------------------------------------------------- escaping

def test_hostile_buyer_text_is_escaped(panel):
    _, aid, oid, _ = panel.paid()
    evil = '<script>alert(1)</script>'
    panel.set_order(
        oid, shipping_name=evil, shipping_phone='"><img src=x onerror=alert(2)>',
        shipping_address={"line1": evil, "line2": "<b>x</b>", "city": "<svg onload=alert(3)>",
                          "state": "S", "pincode": "1", "country": "IN"})
    panel.db(lambda s: s.merge(PaymentEvent(
        provider="razorpay", event_id="evt_h", event_type="<i>t</i>", order_id=oid,
        outcome="anomaly_<u>x", detail={"k": evil})))
    panel.db(lambda s: s.execute(update(User).where(User.email.like("%@b.test"))
                                 .values(full_name="<script>alert(9)</script>")))
    for path in ("/admin/orders", f"/admin/orders/{oid}", f"/admin/orders/{oid}/confirm/fulfil",
                 "/admin/orders?status=needs_refund"):
        html = panel.c.get(path).text
        for raw in ("<script>alert", "<img src=x", "<svg onload", "<b>x</b>", "<i>t</i>", "<u>x"):
            assert raw not in html, (path, raw)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in panel.c.get(f"/admin/orders/{oid}").text


def test_flash_messages_are_escaped(panel):
    r = panel.c.get("/admin/orders?error=%3Cscript%3Ealert(1)%3C/script%3E")
    assert "<script>alert(1)" not in r.text
