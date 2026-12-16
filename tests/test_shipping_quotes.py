"""Per-order shipping quotes for overseas buyers (issue #102): request, the admin's answer, paying a
quote through the ordinary checkout, closing and expiry. Built on the checkout harness in
tests/test_orders.py (fake provider, no network); the races are in tests/test_orders_postgres.py."""
import csv
import io
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.admin_panel.auth import get_session_admin_user
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.notification import Notification
from app.models.order import Order, OrderStatus, Payment, PaymentStatus
from app.models.shipping_quote import ShippingQuote
from app.models.user import User
from app.services import artworks as artworks_service
from app.services import quote_state
from app.services.payment_provider import ProviderUnavailableError, get_payment_provider
from tests.test_orders import (  # noqa: F401  (fixture)
    ADDRESS, API, BODY, PAST, PRICE, Env, captured, env, refund_event,
)

QUOTES = f"{API}/me/shipping-quotes"
OVERSEAS = {"line1": "221B Baker Street", "city": "London", "country": "GB",
            "postal_code": "NW1 6XE"}
CONTACT = {"shipping_name": "Jane Doe", "shipping_phone": "+44 7700 900123"}
SHIPPING = "4500.50"
TOTAL = "20500.60"  # 16000.10 + 4500.50
TOTAL_PAISE = 2050060

CLOSED = "This quote was closed because the artwork is no longer available"


class Q:
    def __init__(self, env: Env):
        self.env = env
        self.c = env.c
        self.admin = User(id=uuid.uuid4(), email="admin@picasso.test", full_name="Admin", is_admin=True)
        env.add(self.admin)
        app.dependency_overrides[get_session_admin_user] = lambda: self.admin

    # ---- buyer ----
    def request(self, uid, aid, **changes):
        body = {"artwork_id": str(aid), **CONTACT, "address": dict(OVERSEAS), **changes}
        return self.c.post(QUOTES, json=body, headers=self.env.headers(uid))

    def mine(self, uid):
        r = self.c.get(QUOTES, headers=self.env.headers(uid))
        assert r.status_code == 200, r.text
        return r.json()["items"]

    def order(self, uid, qid, accept=True):
        return self.c.post(f"{QUOTES}/{qid}/order", json={"accept_duties": accept},
                           headers=self.env.headers(uid))

    # ---- admin ----
    def token(self):
        page = self.c.get("/admin/quotes").text
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def post(self, path, csrf=True, **data):
        if csrf:
            data["csrf_token"] = self.token()
        return self.c.post(path, data=data, follow_redirects=False)

    def send(self, qid, shipping=SHIPPING, note="", seen=PRICE, csrf=True):
        return self.post(f"/admin/quotes/{qid}/send", csrf=csrf, shipping=shipping, note=note,
                         seen_price=seen)

    def decline(self, qid, reason="We cannot ship there.", csrf=True):
        return self.post(f"/admin/quotes/{qid}/decline", csrf=csrf, reason=reason)

    # ---- shortcuts ----
    def requested(self, uid=None, **work):
        uid = uid or self.env.user()
        aid = self.env.work(**work)
        r = self.request(uid, aid)
        assert r.status_code == 201, r.text
        return uid, aid, uuid.UUID(r.json()["id"])

    def quoted(self, uid=None, **work):
        uid, aid, qid = self.requested(uid, **work)
        r = self.send(qid)
        assert r.status_code == 303 and "error" not in r.headers["location"], r.headers["location"]
        return uid, aid, qid

    def ordered(self):
        uid, aid, qid = self.quoted()
        r = self.order(uid, qid)
        assert r.status_code == 201, r.text
        return uid, aid, qid, uuid.UUID(r.json()["order"]["id"]), r.json()["razorpay"]["order_id"]

    def paid(self):
        uid, aid, qid, oid, rzp = self.ordered()
        pay = self.env.capture_at_provider(rzp, TOTAL_PAISE)
        assert self.env.pay(oid, uid, rzp, pay).status_code == 200
        return uid, aid, qid, oid

    # ---- database ----
    def db(self, fn):
        async def go():
            async with self.env.h.session() as s:
                r = await fn(s)
                await s.commit()
                return r

        return self.env.h.run(go())

    def quote(self, qid) -> ShippingQuote:
        return self.env.get(ShippingQuote, qid)

    def set_quote(self, qid, **values):
        self.db(lambda s: s.execute(update(ShippingQuote).where(ShippingQuote.id == qid).values(**values)))

    def set_artwork(self, aid, **values):
        self.db(lambda s: s.execute(update(Artwork).where(Artwork.id == aid).values(**values)))

    def notes(self, uid, prefix="shipping_quote"):
        async def go(s):
            rows = await s.execute(select(Notification).where(Notification.user_id == uid))
            return [n for n in rows.scalars() if n.kind.startswith(prefix)]

        return self.db(go)

    def audit(self, aid):
        async def go(s):
            return list((await s.execute(
                select(AdminAuditLog).where(AdminAuditLog.artwork_id == aid))).scalars())

        return self.db(go)

    def sweep(self):
        async def go():
            async with self.env.h.session() as s:
                await quote_state.sweep(s)

        self.env.h.run(go())


@pytest.fixture
def q(env):
    return Q(env)


# ---------------------------------------------------------------- requesting

def test_request_a_quote(q):
    uid, aid, qid = q.requested()
    [item] = q.mine(uid)
    assert item["id"] == str(qid) and item["status"] == "requested"
    assert item["artwork"]["id"] == str(aid) and item["artwork"]["title"] == "Niyantran"
    assert item["address"] == {"line1": "221B Baker Street", "line2": None, "city": "London",
                               "state": None, "postal_code": "NW1 6XE", "country": "GB"}
    assert item["shipping_phone"] == "+447700900123" and item["currency"] == "INR"
    assert item["artwork_price"] is item["shipping_amount"] is item["total"] is None
    assert item["expires_at"] is item["order_id"] is None
    # nothing is reserved by asking
    assert q.env.artwork(aid).status == ArtworkStatus.published


def test_requests_need_a_login(q):
    aid = q.env.work()
    assert q.c.post(QUOTES, json={}).status_code == 401
    assert q.c.get(QUOTES).status_code == 401
    assert q.c.post(f"{QUOTES}/{uuid.uuid4()}/order", json={"accept_duties": True}).status_code == 401
    assert q.env.artwork(aid).status == ArtworkStatus.published


@pytest.mark.parametrize("changes", [
    {"address": {**OVERSEAS, "country": "IN"}},
    {"address": {**OVERSEAS, "country": "in"}},
    {"address": {**OVERSEAS, "country": "ZZ"}},
    {"address": {**OVERSEAS, "country": "United Kingdom"}},
    {"address": {"line1": "x", "country": "GB"}},
    {"shipping_phone": "98765 43210"},  # no country code
    {"shipping_phone": "+44 12"},
    {"shipping_phone": "+44 7700 abc123"},
    {"shipping_name": "  "},
    {"shipping_name": "\x00"},
])
def test_bad_addresses_are_refused(q, changes):
    uid, aid = q.env.user(), q.env.work()
    assert q.request(uid, aid, **changes).status_code == 422
    assert q.mine(uid) == []


def test_country_is_upper_cased_and_nul_bytes_dropped(q):
    uid, aid = q.env.user(), q.env.work()
    r = q.request(uid, aid, address={**OVERSEAS, "country": "gb", "city": "Lon\x00don"})
    assert r.status_code == 201
    assert (r.json()["address"]["country"], r.json()["address"]["city"]) == ("GB", "London")


@pytest.mark.parametrize("work,code,detail", [
    ({"status": ArtworkStatus.draft}, 404, "Artwork not found"),
    ({"status": ArtworkStatus.unlisted}, 404, "Artwork not found"),
    ({"status": ArtworkStatus.sold}, 409, "This artwork is no longer available"),
    ({"status": ArtworkStatus.reserved}, 409, "This artwork is no longer available"),
    ({"listing": ListingType.display, "price": None}, 409,
     "This artwork is not for sale at a fixed price"),
])
def test_only_a_for_sale_published_work(q, work, code, detail):
    r = q.request(q.env.user(), q.env.work(**work))
    assert (r.status_code, r.json()["detail"]) == (code, detail)


def test_own_artwork_and_deactivated_artist_are_refused(q):
    aid = q.env.work()
    r = q.request(q.env.artist_uid, aid)
    assert (r.status_code, r.json()["detail"]) == (403, "You can't buy your own artwork")
    q.db(lambda s: s.execute(update(User).where(User.id == q.env.artist_uid).values(is_active=False)))
    r = q.request(q.env.user(), aid)
    assert (r.status_code, r.json()["detail"]) == (404, "Artwork not found")
    assert q.request(q.env.user(), uuid.uuid4()).status_code == 404


def test_double_submit_returns_the_same_request(q):
    uid, aid, qid = q.requested()
    again = q.request(uid, aid)
    assert again.status_code == 200 and again.json()["id"] == str(qid)
    other = q.request(uid, aid, address={**OVERSEAS, "city": "Leeds"})
    assert (other.status_code, other.json()["detail"]) == (
        409, "You already have an open quote request for this artwork")
    q.send(qid)
    assert q.request(uid, aid).status_code == 200  # quoted is still open
    assert len(q.mine(uid)) == 1


def test_at_most_five_open_quotes(q):
    uid = q.env.user()
    made = [q.requested(uid)[2] for _ in range(5)]
    r = q.request(uid, q.env.work())
    assert r.status_code == 409 and r.json()["detail"].startswith("You already have 5 open quote requests")
    q.decline(made[0])
    assert q.request(uid, q.env.work()).status_code == 201


def test_a_buyer_sees_only_their_own_quotes(q):
    uid, _, qid = q.quoted()
    other = q.env.user()
    assert q.mine(other) == []
    r = q.order(other, qid)
    assert (r.status_code, r.json()["detail"]) == (404, "Quote not found")
    assert q.order(uid, uuid.uuid4()).status_code == 404


def test_quote_list_pagination(q):
    uid = q.env.user()
    for _ in range(3):
        q.requested(uid)
    first = q.c.get(f"{QUOTES}?limit=2", headers=q.env.headers(uid))
    assert first.headers["cache-control"] == "private, no-store"
    second = q.c.get(f"{QUOTES}?limit=2&cursor={first.json()['next_cursor']}", headers=q.env.headers(uid))
    ids = [i["id"] for i in first.json()["items"] + second.json()["items"]]
    assert len(set(ids)) == 3 and second.json()["next_cursor"] is None
    bad = q.c.get(f"{QUOTES}?cursor=nope", headers=q.env.headers(uid))
    assert (bad.status_code, bad.json()["detail"]) == (400, "Invalid cursor")


# ---------------------------------------------------------------- the admin's answer

def test_quoting_fixes_price_and_shipping_and_notifies(q):
    uid, aid, qid = q.quoted()
    q.set_artwork(aid, price=Decimal("99999.00"))  # later price changes do not touch the quote
    [item] = q.mine(uid)
    assert (item["status"], item["artwork_price"], item["shipping_amount"], item["total"]) == (
        "quoted", PRICE, SHIPPING, TOTAL)
    expires = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
    assert timedelta(days=6, hours=23) < expires - datetime.now(timezone.utc) <= timedelta(days=7)
    [note] = q.notes(uid)
    assert (note.kind, note.link_url) == ("shipping_quote_ready", "/quotes")
    [entry] = q.audit(aid)
    assert entry.action == "shipping_quote_sent" and entry.target_user_id == uid


def test_admin_pages_show_the_request_and_badge(q):
    uid, aid, qid = q.requested()
    q.set_artwork(aid, width_cm=60, height_cm=90)
    listing = q.c.get("/admin/quotes").text
    assert "GB" in listing and "Niyantran" in listing and 'Shipping quotes <span class="badge">1</span>' in listing
    detail = q.c.get(f"/admin/quotes/{qid}").text
    for text in ("221B Baker Street", "NW1 6XE", "+447700900123", "Jane Doe", "60", "90", "@b.test", PRICE):
        assert text in detail, text
    assert 'Shipping quotes <span class="badge">1</span>' in q.c.get("/admin/orders").text
    q.send(qid)
    assert 'Shipping quotes <span class="badge">' not in q.c.get("/admin/quotes").text


def test_preview_shows_the_total_and_changes_nothing(q):
    _, _, qid = q.requested()
    page = q.post(f"/admin/quotes/{qid}/preview", shipping=SHIPPING, note="Crated", seen_price=PRICE)
    assert page.status_code == 200 and TOTAL in page.text and "Crated" in page.text
    assert q.quote(qid).status == "requested"


@pytest.mark.parametrize("shipping", ["", "0", "-5", "1,500", "12.345", "abc", "1e3", "10000000"])
def test_bad_shipping_amounts_are_refused(q, shipping):
    _, _, qid = q.requested()
    r = q.send(qid, shipping=shipping)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert q.quote(qid).status == "requested"


def test_a_price_change_between_looking_and_sending_is_caught(q):
    _, aid, qid = q.requested()
    q.set_artwork(aid, price=Decimal("20000"))
    r = q.send(qid)
    assert "error=" in r.headers["location"] and "price" in r.headers["location"]
    assert q.quote(qid).status == "requested"


def test_admin_posts_need_csrf(q):
    _, _, qid = q.requested()
    assert q.send(qid, csrf=False).status_code == 403
    assert q.decline(qid, csrf=False).status_code == 403
    assert q.post(f"/admin/quotes/{qid}/preview", csrf=False, shipping="1").status_code == 403
    assert q.quote(qid).status == "requested"


def test_admin_pages_need_an_admin_session(q):
    _, _, qid = q.requested()
    del app.dependency_overrides[get_session_admin_user]
    for path in ("/admin/quotes", f"/admin/quotes/{qid}"):
        r = q.c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    r = q.c.post(f"/admin/quotes/{qid}/send", data={"shipping": "1"}, follow_redirects=False)
    assert r.status_code in (303, 403)
    assert q.quote(qid).status == "requested"


def test_a_quote_is_answered_once(q):
    uid, _, qid = q.quoted()
    r = q.send(qid, shipping="1.00")
    assert "error=" in r.headers["location"]
    assert q.quote(qid).shipping_amount == Decimal(SHIPPING) and len(q.notes(uid)) == 1


def test_decline_with_a_reason(q):
    uid, aid, qid = q.requested()
    assert "error=" in q.decline(qid, reason="  ").headers["location"]
    assert "error=" not in q.decline(qid).headers["location"]
    [item] = q.mine(uid)
    assert (item["status"], item["decline_reason"]) == ("declined", "We cannot ship there.")
    [note] = q.notes(uid)
    assert note.kind == "shipping_quote_declined" and "We cannot ship there." in note.body
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, "This quote request was declined")
    assert [e.action for e in q.audit(aid)] == ["shipping_quote_declined"]
    assert q.request(uid, aid).status_code == 201  # may ask again


def test_a_sent_quote_can_be_withdrawn_but_not_while_being_paid(q):
    _, _, qid = q.quoted()
    assert "error=" not in q.decline(qid).headers["location"]
    uid, aid, qid, oid, _ = q.ordered()
    assert "error=" in q.decline(qid).headers["location"]
    assert q.quote(qid).status == "quoted"


# ---------------------------------------------------------------- paying

def test_order_from_a_quote_charges_price_plus_shipping(q):
    uid, aid, qid = q.quoted()
    q.set_artwork(aid, price=Decimal("99999.00"))
    r = q.order(uid, qid)
    assert r.status_code == 201, r.text
    order, razorpay = r.json()["order"], r.json()["razorpay"]
    assert (order["amount"], order["artwork_amount"], order["shipping_amount"]) == (TOTAL, PRICE, SHIPPING)
    assert (razorpay["amount"], razorpay["currency"]) == (TOTAL_PAISE, "INR")
    assert q.env.provider.orders[-1]["amount"] == TOTAL_PAISE
    assert order["shipping_country"] == "GB" and order["quote_id"] == str(qid)
    assert order["shipping_address"] is None
    assert order["overseas_address"] == {"line1": "221B Baker Street", "line2": None, "city": "London",
                                         "state": None, "postal_code": "NW1 6XE", "country": "GB"}
    assert order["status"] == "pending_payment"
    assert q.env.artwork(aid).status == ArtworkStatus.reserved
    row = q.quote(qid)
    assert row.status == "quoted" and row.duties_accepted_at is not None
    assert q.mine(uid)[0]["order_id"] == order["id"]
    window = datetime.fromisoformat(order["payment_due_at"].replace("Z", "+00:00"))
    assert timedelta(minutes=29) < window.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc) <= timedelta(minutes=30)
    # the ordinary order reads work for it
    got = q.c.get(f"{API}/me/orders/{order['id']}", headers=q.env.headers(uid))
    assert got.status_code == 200 and got.json()["overseas_address"]["country"] == "GB"


@pytest.mark.parametrize("body", [{"accept_duties": False}, {}, {"accept_duties": "yes"}])
def test_duties_must_be_accepted(q, body):
    uid, aid, qid = q.quoted()
    r = q.c.post(f"{QUOTES}/{qid}/order", json=body, headers=q.env.headers(uid))
    assert r.status_code in (400, 422)
    if body.get("accept_duties") is False:
        assert r.json()["detail"] == "Please accept that import duties and local taxes are yours to pay."
    assert q.env.orders_for(aid) == []


def test_client_supplied_amounts_are_ignored(q):
    uid, _, qid = q.quoted()
    r = q.c.post(f"{QUOTES}/{qid}/order", headers=q.env.headers(uid), json={
        "accept_duties": True, "amount": "1.00", "shipping_amount": "0", "artwork_price": "1"})
    assert r.status_code == 201 and r.json()["razorpay"]["amount"] == TOTAL_PAISE


def test_paying_twice_returns_the_same_order(q):
    uid, aid, qid, oid, rzp = q.ordered()
    r = q.order(uid, qid)
    assert r.status_code == 200
    assert (r.json()["order"]["id"], r.json()["razorpay"]["order_id"]) == (str(oid), rzp)
    assert len(q.env.orders_for(aid)) == 1 and q.env.provider.create_calls == 1


def test_a_request_not_yet_quoted_cannot_be_paid(q):
    uid, aid, qid = q.requested()
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, "This quote is not ready yet")


def test_an_expired_quote_cannot_be_paid(q):
    uid, aid, qid = q.quoted()
    q.set_quote(qid, expires_at=PAST)
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, "This quote has expired. Please request a new one.")
    assert q.quote(qid).status == "expired" and q.env.orders_for(aid) == []
    assert q.request(uid, aid).status_code == 201


def test_expiry_is_reported_on_read(q):
    uid, _, qid = q.quoted()
    q.set_quote(qid, expires_at=PAST)
    assert q.mine(uid)[0]["status"] == "expired"


def test_an_order_made_in_time_outlives_the_quote(q):
    uid, aid, qid, oid, rzp = q.ordered()
    q.set_quote(qid, expires_at=PAST)
    q.sweep()
    assert q.quote(qid).status == "quoted"
    assert q.order(uid, qid).status_code == 200  # still resumable
    pay = q.env.capture_at_provider(rzp, TOTAL_PAISE)
    assert q.env.pay(oid, uid, rzp, pay).status_code == 200
    assert q.quote(qid).status == "paid"


def test_reservation_expiry_leaves_the_quote_payable_again(q):
    uid, aid, qid, oid, rzp = q.ordered()
    q.env.expire(oid)
    r = q.order(uid, qid)
    assert r.status_code == 201 and r.json()["order"]["id"] != str(oid)
    assert q.env.order(oid).status == OrderStatus.cancelled
    assert r.json()["razorpay"]["amount"] == TOTAL_PAISE


def test_another_buyer_holding_the_work_does_not_close_the_quote(q):
    uid, aid, qid = q.quoted()
    other = q.env.user()
    assert q.env.buy(aid, other).status_code == 201
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (
        409, "Another buyer is paying for this artwork right now. Please try again later.")
    q.sweep()
    assert q.quote(qid).status == "quoted"


def test_domestic_checkout_and_quote_order_do_not_overwrite_each_other(q):
    uid, aid, qid = q.quoted()
    assert q.env.buy(aid, uid).status_code == 201  # domestic first
    r = q.order(uid, qid)
    assert r.status_code == 409 and r.json()["detail"].startswith("You already have an order")

    uid, aid, qid, oid, _ = q.ordered()
    r = q.env.buy(aid, uid)
    assert r.status_code == 409 and r.json()["detail"].startswith("You have an overseas order")
    order = q.env.order(oid)
    assert order.shipping_country == "GB" and order.shipping_address["country"] == "GB"


def test_payments_unconfigured_or_down(q):
    uid, aid, qid = q.quoted()
    app.dependency_overrides[get_payment_provider] = lambda: None
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (503, "Payments are not available yet")
    app.dependency_overrides[get_payment_provider] = lambda: q.env.provider
    q.env.provider.create_error = ProviderUnavailableError("timeout")
    assert q.order(uid, qid).status_code == 503
    assert q.env.artwork(aid).status == ArtworkStatus.published
    q.env.provider.create_error = None
    assert q.order(uid, qid).status_code == 201


def test_own_and_deactivated_artist_refused_at_payment(q):
    uid, aid, qid = q.quoted()
    q.db(lambda s: s.execute(update(User).where(User.id == q.env.artist_uid).values(is_active=False)))
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, CLOSED)
    assert q.quote(qid).status == "closed" and q.env.orders_for(aid) == []


# ---------------------------------------------------------------- settling

def test_paying_marks_quote_paid_and_records_the_artwork_price_as_sold(q):
    uid, aid, qid, oid = q.paid()
    art = q.env.artwork(aid)
    assert (art.status, art.sold_price) == (ArtworkStatus.sold, Decimal(PRICE))  # not the total
    assert q.quote(qid).status == "paid"
    item = q.mine(uid)[0]
    assert (item["status"], item["order_id"]) == ("paid", str(oid))


def test_webhook_settles_a_quote_order_and_replays_are_ignored(q):
    uid, aid, qid, oid, rzp = q.ordered()
    assert q.env.hook(captured(rzp, amount=TOTAL_PAISE)).json()["outcome"] == "paid"
    assert q.env.hook(captured(rzp, amount=TOTAL_PAISE)).json()["status"] == "duplicate"
    assert q.env.hook(captured(rzp, amount=TOTAL_PAISE, event="order.paid"), "evt_2").json()["outcome"] == "already_paid"
    assert q.quote(qid).status == "paid"


def test_paying_only_the_artwork_price_is_an_anomaly(q):
    uid, aid, qid, oid, rzp = q.ordered()
    r = q.env.hook(captured(rzp, amount=1600010))  # shipping left out
    assert r.json()["outcome"] == "anomaly_amount_mismatch"
    assert q.env.order(oid).status == OrderStatus.pending_payment
    assert q.quote(qid).status == "quoted"
    assert "needs refund" in q.c.get("/admin/orders?status=needs_refund").text


def test_late_capture_revives_a_free_work(q):
    uid, aid, qid, oid, rzp = q.ordered()
    q.env.expire(oid)
    q.mine(uid)
    q.c.get(f"{API}/me/orders", headers=q.env.headers(uid))
    q.set_quote(qid, expires_at=PAST)
    q.sweep()
    assert q.env.hook(captured(rzp, amount=TOTAL_PAISE)).json()["outcome"] == "revived"
    assert q.quote(qid).status == "paid"
    assert q.env.artwork(aid).sold_price == Decimal(PRICE)


def test_late_capture_on_a_taken_work_needs_refund(q):
    uid, aid, qid, oid, rzp = q.ordered()
    q.env.expire(oid)
    assert q.env.buy(aid, q.env.user()).status_code == 201
    assert q.env.hook(captured(rzp, amount=TOTAL_PAISE)).json()["outcome"] == "needs_refund"
    assert q.env.payment(oid).status == PaymentStatus.captured
    assert q.env.order(oid).status == OrderStatus.cancelled and q.quote(qid).status == "quoted"


def test_full_refund_is_of_the_total(q):
    uid, aid, qid, oid = q.paid()
    assert q.env.hook(refund_event(amount=1600010), "evt_part").json()["outcome"] == "partial_refund_ignored"
    assert q.env.hook(refund_event(amount=TOTAL_PAISE), "evt_full").json()["outcome"] == "refunded"
    assert q.env.order(oid).status == OrderStatus.refunded


def test_artist_sees_the_artwork_price_and_no_buyer_details(q):
    q.paid()
    r = q.c.get(f"{API}/studio/orders", headers=q.env.headers(q.env.artist_uid))
    assert r.json()["items"][0]["amount"] == PRICE
    for secret in ("Baker", "London", "GB", "Jane", "7700", SHIPPING, TOTAL):
        assert secret not in r.text
    assert q.c.get("/api/v1/me/shipping-quotes", headers=q.env.headers(q.env.artist_uid)).json()["items"] == []


def test_admin_orders_show_shipping_and_country(q):
    _, _, qid, oid = q.paid()
    detail = q.c.get(f"/admin/orders/{oid}").text
    for text in (SHIPPING, TOTAL, PRICE, "NW1 6XE", "GB", str(qid)):
        assert text in detail, text
    rows = list(csv.reader(io.StringIO(
        q.c.get("/admin/orders/export.csv").content.decode("utf-8-sig"))))
    row = dict(zip(rows[0], rows[1]))
    assert (row["Amount"], row["Shipping amount"], row["Country"]) == (TOTAL, SHIPPING, "GB")
    assert "NW1 6XE" in row["Shipping address"]


def test_domestic_orders_are_unchanged(q):
    uid, aid = q.env.user(), q.env.work()
    order = q.env.buy(aid, uid).json()["order"]
    assert (order["amount"], order["artwork_amount"], order["shipping_amount"]) == (PRICE, PRICE, "0.00")
    assert order["shipping_country"] == "IN" and order["quote_id"] is None
    assert order["shipping_address"]["pincode"] == "411001" and order["overseas_address"] is None


# ---------------------------------------------------------------- closing

def test_a_sale_closes_other_open_quotes_at_once(q):
    uid, aid, qid = q.quoted()
    waiting = q.env.user()
    other = uuid.UUID(q.request(waiting, aid).json()["id"])
    buyer = q.env.user()
    r = q.env.buy(aid, buyer)
    rzp = r.json()["razorpay"]["order_id"]
    pay = q.env.capture_at_provider(rzp, 1600010)
    assert q.env.pay(r.json()["order"]["id"], buyer, rzp, pay).status_code == 200
    assert (q.quote(qid).status, q.quote(other).status) == ("closed", "closed")
    assert [n.kind for n in q.notes(waiting)] == ["shipping_quote_closed"]
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, CLOSED)


def test_unlisting_closes_quotes_at_once(q):
    uid, aid, qid = q.quoted()

    async def unlist(s):
        art = (await s.execute(select(Artwork).where(Artwork.id == aid))).scalar_one()
        await artworks_service.set_artwork_status(s, art, "unlisted")

    q.db(unlist)
    assert q.quote(qid).status == "closed"
    assert sorted(n.kind for n in q.notes(uid)) == ["shipping_quote_closed", "shipping_quote_ready"]


@pytest.mark.parametrize("change", ["display", "sold", "deleted", "artist", "buyer"])
def test_the_sweep_closes_withdrawn_works(q, change):
    uid, aid, qid = q.requested()
    if change == "display":
        q.set_artwork(aid, listing_type=ListingType.display, price=None)
    elif change == "sold":
        q.set_artwork(aid, status=ArtworkStatus.sold)
    elif change == "deleted":
        q.set_artwork(aid, deleted_at=datetime.now(timezone.utc))
    else:
        who = q.env.artist_uid if change == "artist" else uid
        q.db(lambda s: s.execute(update(User).where(User.id == who).values(is_active=False)))
    q.sweep()
    q.sweep()
    assert q.quote(qid).status == "closed"
    assert [n.kind for n in q.notes(uid)] == ["shipping_quote_closed"]
    r = q.send(qid)
    assert "error=" in r.headers["location"]


def test_quoting_a_withdrawn_work_is_refused(q):
    _, aid, qid = q.requested()
    q.set_artwork(aid, status=ArtworkStatus.unlisted)
    r = q.send(qid)
    assert "error=" in r.headers["location"] and q.quote(qid).status == "closed"


# ---------------------------------------------------------------- buyer cancel, request expiry, sweep, warning

def cancel(q, uid, qid):
    return q.c.post(f"{QUOTES}/{qid}/cancel", headers=q.env.headers(uid))


@pytest.mark.parametrize("sent", [False, True])
def test_buyer_cancels_an_open_quote_and_frees_the_slot(q, sent):
    uid, aid, qid = q.quoted() if sent else q.requested()
    r = cancel(q, uid, qid)
    assert r.status_code == 200 and r.json()["id"] == str(qid) and r.json()["status"] == "cancelled"
    assert q.quote(qid).status == "cancelled"
    assert q.request(uid, aid).status_code == 201  # may ask again, even with a new address
    again = cancel(q, uid, qid)  # idempotent
    assert again.status_code == 200 and again.json()["status"] == "cancelled"
    r = q.order(uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, "This quote was cancelled")
    assert "error=" in q.send(qid).headers["location"]
    assert "error=" in q.decline(qid).headers["location"]


def test_cancel_is_the_buyers_own_and_needs_a_login(q):
    uid, _, qid = q.quoted()
    other = q.env.user()
    r = cancel(q, other, qid)
    assert (r.status_code, r.json()["detail"]) == (404, "Quote not found")
    assert cancel(q, uid, uuid.uuid4()).status_code == 404
    assert q.c.post(f"{QUOTES}/{qid}/cancel").status_code == 401
    assert q.quote(qid).status == "quoted"


def test_cancel_is_refused_while_an_order_awaits_payment_and_after_payment(q):
    uid, aid, qid, oid, rzp = q.ordered()
    r = cancel(q, uid, qid)
    assert r.status_code == 409 and r.json()["detail"].startswith("You have an order for this quote awaiting payment")
    assert q.quote(qid).status == "quoted" and q.env.order(oid).status == OrderStatus.pending_payment
    pay = q.env.capture_at_provider(rzp, TOTAL_PAISE)
    assert q.env.pay(oid, uid, rzp, pay).status_code == 200
    r = cancel(q, uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, "This quote can no longer be cancelled")
    assert q.quote(qid).status == "paid" and q.env.order(oid).status == OrderStatus.paid


def test_cancel_after_the_reservation_lapsed_is_allowed(q):
    uid, aid, qid, oid, _ = q.ordered()
    q.env.expire(oid)
    assert cancel(q, uid, qid).status_code == 200
    assert q.env.order(oid).status == OrderStatus.cancelled


@pytest.mark.parametrize("how", ["declined", "expired", "closed"])
def test_cancel_of_a_finished_quote_is_a_clear_409(q, how):
    uid, aid, qid = q.quoted()
    if how == "declined":
        q.decline(qid)
    elif how == "expired":
        q.set_quote(qid, expires_at=PAST)
    else:
        q.set_artwork(aid, status=ArtworkStatus.unlisted)
    r = cancel(q, uid, qid)
    assert (r.status_code, r.json()["detail"]) == (409, "This quote can no longer be cancelled")
    assert q.quote(qid).status == how


def test_unanswered_requests_expire_after_14_days_and_notify(q):
    uid, aid, qid = q.requested()
    q.set_quote(qid, created_at=datetime.now(timezone.utc) - timedelta(days=13, hours=23))
    q.sweep()
    assert q.quote(qid).status == "requested"
    q.set_quote(qid, created_at=datetime.now(timezone.utc) - timedelta(days=14, minutes=1))
    q.sweep()
    q.sweep()
    assert q.quote(qid).status == "expired"
    [note] = q.notes(uid)
    assert (note.kind, note.link_url) == ("shipping_quote_expired", "/quotes")
    assert q.mine(uid)[0]["status"] == "expired"
    assert q.request(uid, aid).status_code == 201
    assert "error=" in q.send(qid).headers["location"]


def test_quoted_expiry_still_sends_no_notification(q):
    uid, _, qid = q.quoted()
    q.set_quote(qid, expires_at=PAST)
    q.sweep()
    assert q.quote(qid).status == "expired"
    assert [n.kind for n in q.notes(uid)] == ["shipping_quote_ready"]


def test_one_failing_artwork_does_not_stop_the_sweep(q, monkeypatch):
    u1, a1, q1 = q.requested()
    u2, a2, q2 = q.requested()
    q.set_artwork(a1, status=ArtworkStatus.unlisted)
    q.set_artwork(a2, status=ArtworkStatus.unlisted)
    real = quote_state.refresh_artwork_quotes

    async def flaky(db, artwork, now=None):
        if artwork.id == a1:
            raise RuntimeError("boom")
        return await real(db, artwork, now)

    monkeypatch.setattr(quote_state, "refresh_artwork_quotes", flaky)
    import logging

    seen = []

    class Grab(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    logger = logging.getLogger("app.quotes")  # own handler: other tests may alter propagation
    handler, was_disabled = Grab(), logger.disabled
    logger.disabled = False
    logger.addHandler(handler)
    try:
        q.sweep()
    finally:
        logger.removeHandler(handler)
        logger.disabled = was_disabled
    assert q.quote(q2).status == "closed" and q.quote(q1).status == "requested"
    assert any(str(a1) in m for m in seen)


def test_admin_detail_warns_when_the_price_moved_since_quoting(q):
    uid, aid, qid = q.quoted()
    assert "price changed" not in q.c.get(f"/admin/quotes/{qid}").text
    q.set_artwork(aid, price=Decimal("20000.00"))
    page = q.c.get(f"/admin/quotes/{qid}").text
    assert "price changed" in page and "20000.00" in page and PRICE in page and "quoted price" in page


def test_kosovo_is_accepted(q):
    uid, aid = q.env.user(), q.env.work()
    r = q.request(uid, aid, address={**OVERSEAS, "country": "xk"})
    assert r.status_code == 201 and r.json()["address"]["country"] == "XK"
