"""Fixed-price checkout, Razorpay payment and webhook, order reads (issue #72, PRD 4.5 and rules
18-20). SQLite stands in for Postgres (row locks are no-ops there); tests/test_orders_postgres.py
runs the race and the migration on a real Postgres when ORDERS_TEST_POSTGRES_URL is set.
No network anywhere: the payment provider is a fake and Razorpay's HTTP API is stubbed with
httpx.MockTransport."""
import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.order import Order, OrderSource, OrderStatus, Payment, PaymentEvent, PaymentStatus
from app.models.user import ArtistStatus, User
from app.services import orders as orders_service
from app.services import payment_provider as pp
from app.services.payment_provider import (
    ProviderPayment, ProviderPaymentNotFoundError, ProviderUnavailableError, ProviderRejectedError,
    get_payment_provider, get_webhook_secret, hmac_sha256_hex, to_paise,
)
from tests.fakes import FakePaymentProvider

API = "/api/v1"
WEBHOOK = f"{API}/webhooks/payments/razorpay"
WHSEC = "whsec-test"
PRICE = "16000.10"
ADDRESS = {"line1": "12 MG Road", "line2": "Flat 4", "city": "Pune", "state": "Maharashtra",
           "pincode": "411001", "country": "IN"}
BODY = {"shipping_name": "Asha Rao", "shipping_phone": "+91 98765 43210", "shipping_address": ADDRESS}
PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)


class Env:
    def __init__(self, client, harness, provider):
        self.c, self.h, self.provider = client, harness, provider
        self.artist_uid, self.artist = self._artist("Elena Frost")
        self.other_artist_uid, self.other_artist = self._artist("Rohan Das")

    # ---- fixtures in the database ----
    def add(self, *objs):
        async def go():
            async with self.h.session() as s:
                s.add_all(objs)
                await s.commit()

        self.h.run(go())

    def _artist(self, name):
        uid = uuid.uuid4()
        self.add(User(id=uid, email=f"{uid.hex}@a.test", full_name=name, artist_status=ArtistStatus.approved))
        pid = uuid.uuid4()
        self.add(ArtistProfile(id=pid, user_id=uid, display_name=name, slug=f"a-{pid.hex[:6]}",
                               primary_medium="Oil"))
        return uid, pid

    def user(self, name="Asha Rao", **kw):
        uid = uuid.uuid4()
        self.add(User(id=uid, email=f"{uid.hex}@b.test", full_name=name, **kw))
        return uid

    def headers(self, uid):
        return {"Authorization": f"Bearer {create_access_token(subject=str(uid))}"}

    def work(self, price=PRICE, status=ArtworkStatus.published, listing=ListingType.sale, artist=None):
        aid = uuid.uuid4()
        self.add(Artwork(
            id=aid, artist_id=artist or self.artist, title="Niyantran", slug=f"w-{aid.hex[:8]}",
            year=2024, medium="Oil", status=status, listing_type=listing,
            price=Decimal(price) if price else None,
        ))
        self.add(ArtworkImage(artwork_id=aid, url="https://x.example/a.jpg", is_primary=True))
        return aid

    def get(self, model, ident):
        async def go():
            async with self.h.session() as s:
                return (await s.execute(select(model).where(model.id == ident))).scalars().one()

        return self.h.run(go())

    def artwork(self, aid) -> Artwork:
        return self.get(Artwork, aid)

    def order(self, oid) -> Order:
        return self.get(Order, oid)

    def orders_for(self, aid) -> list[Order]:
        async def go():
            async with self.h.session() as s:
                return list((await s.execute(select(Order).where(Order.artwork_id == aid))).scalars())

        return self.h.run(go())

    def payment(self, oid) -> Payment:
        async def go():
            async with self.h.session() as s:
                return (await s.execute(select(Payment).where(Payment.order_id == oid))).scalars().one()

        return self.h.run(go())

    def events(self) -> list[PaymentEvent]:
        async def go():
            async with self.h.session() as s:
                return list((await s.execute(select(PaymentEvent))).scalars())

        return self.h.run(go())

    def expire(self, oid):
        async def go():
            async with self.h.session() as s:
                await s.execute(update(Order).where(Order.id == oid).values(payment_due_at=PAST))
                await s.commit()

        self.h.run(go())

    # ---- HTTP ----
    def buy(self, aid, uid, body=None):
        return self.c.post(f"{API}/artworks/{aid}/purchase", json=body or BODY, headers=self.headers(uid))

    def start(self, uid=None, **work):
        """A buyer, a work, and a pending order for it."""
        uid = uid or self.user()
        aid = self.work(**work)
        r = self.buy(aid, uid)
        assert r.status_code == 201, r.text
        return uid, aid, uuid.UUID(r.json()["order"]["id"]), r.json()["razorpay"]["order_id"]

    def capture_at_provider(self, rzp_order, amount, pay_id="pay_OK1", status="captured", currency="INR"):
        self.provider.payments[pay_id] = ProviderPayment(
            id=pay_id, order_id=rzp_order, status=status, amount=amount, currency=currency)
        return pay_id

    def pay(self, oid, uid, rzp_order, pay_id, signature=None):
        return self.c.post(f"{API}/orders/{oid}/pay", headers=self.headers(uid), json={
            "razorpay_payment_id": pay_id, "razorpay_order_id": rzp_order,
            "razorpay_signature": signature or self.provider.sign(rzp_order, pay_id),
        })

    def hook(self, payload, event_id="evt_1", secret=WHSEC, sign=True, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        headers = {"X-Razorpay-Event-Id": event_id, "Content-Type": "application/json"}
        if sign:
            headers["X-Razorpay-Signature"] = hmac_sha256_hex(secret, body)
        return self.c.post(WEBHOOK, content=body, headers=headers)


def captured(rzp_order, pay_id="pay_OK1", amount=1600010, currency="INR", event="payment.captured"):
    return {"event": event, "payload": {"payment": {"entity": {
        "id": pay_id, "order_id": rzp_order, "amount": amount, "currency": currency,
        "status": "captured", "method": "upi", "email": "private@buyer.test",
        "contact": "+919876543210"}}}}


def refund_event(pay_id="pay_OK1", amount=1600010):
    return {"event": "refund.processed", "payload": {"refund": {"entity": {
        "id": "rfnd_1", "payment_id": pay_id, "amount": amount, "status": "processed"}}}}


@pytest.fixture
def env(harness):
    provider = FakePaymentProvider()

    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_payment_provider] = lambda: provider
    app.dependency_overrides[get_webhook_secret] = lambda: WHSEC
    yield Env(TestClient(app), harness, provider)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------- money

@pytest.mark.parametrize("rupees,paise", [
    ("16000.10", 1600010), ("0.01", 1), ("19.99", 1999), ("0.30", 30), ("1", 100),
    ("999999999.99", 99999999999), ("45000.00", 4500000), ("0.29", 29), ("1.15", 115),
])
def test_to_paise_is_exact(rupees, paise):
    assert to_paise(Decimal(rupees)) == paise
    assert isinstance(to_paise(Decimal(rupees)), int)


@pytest.mark.parametrize("bad", ["0", "-1", "1.005", "NaN", "Infinity", "10.001"])
def test_to_paise_refuses_what_it_cannot_charge(bad):
    with pytest.raises(ValueError):
        to_paise(Decimal(bad))


def test_to_paise_refuses_floats():
    with pytest.raises(TypeError):
        to_paise(19.99)


def test_razorpay_numbers_must_be_integers():
    assert pp.paise_int(1600010) == 1600010
    for bad in (1600010.0, Decimal("1600010.0"), "1600010", True, -1, None):
        assert pp.paise_int(bad) is None
    assert pp.parse_json(b'{"amount": 12.5}')["amount"] == Decimal("12.5")  # never a float


@pytest.mark.parametrize("price,paise", [("16000.10", 1600010), ("19.99", 1999), ("0.30", 30)])
def test_purchase_charges_the_exact_paise(env, price, paise):
    uid = env.user()
    aid = env.work(price=price)
    r = env.buy(aid, uid)
    assert r.status_code == 201
    assert r.json()["razorpay"]["amount"] == paise
    assert env.provider.orders[-1]["amount"] == paise
    assert r.json()["order"]["amount"] == price  # a string, two decimals


# ---------------------------------------------------------------- purchase

def test_purchase_reserves_and_returns_checkout(env):
    uid = env.user()
    aid = env.work()
    r = env.buy(aid, uid)
    assert r.status_code == 201, r.text
    body = r.json()
    order = body["order"]
    assert body["razorpay"] == {"key_id": "rzp_test_fake", "order_id": "order_FAKE0001",
                                "amount": 1600010, "currency": "INR"}
    assert order["status"] == "pending_payment" and order["amount"] == PRICE
    assert order["order_number"].startswith(f"CNV-{datetime.now().year}-")
    assert order["shipping_name"] == "Asha Rao"
    assert order["shipping_phone"] == "+919876543210"  # spaces removed
    assert order["shipping_address"] == ADDRESS
    assert order["payment_status"] == "created"
    assert order["artwork"]["title"] == "Niyantran" and order["artwork"]["artist_name"] == "Elena Frost"
    assert "provider" not in json.dumps(order) and "secret" not in json.dumps(body).lower()
    row, art = env.order(uuid.UUID(order["id"])), env.artwork(aid)
    assert art.status == ArtworkStatus.reserved and art.price == Decimal(PRICE)
    due = row.payment_due_at.replace(tzinfo=timezone.utc)
    assert timedelta(minutes=29) < due - datetime.now(timezone.utc) <= timedelta(minutes=30)
    assert orders_service.PAYMENT_WINDOW == timedelta(minutes=30)
    assert env.provider.orders[0]["receipt"] == order["order_number"]
    assert env.payment(row.id).provider_ref == "order_FAKE0001"
    assert row.source == OrderSource.direct and row.platform_fee == 0 and row.artist_payout == 0


def test_purchase_needs_a_signed_in_user(env):
    aid = env.work()
    assert env.c.post(f"{API}/artworks/{aid}/purchase", json=BODY).status_code == 401
    assert env.artwork(aid).status == ArtworkStatus.published


def test_must_change_password_user_cannot_buy(env):
    uid = env.user(must_change_password=True)
    aid = env.work()
    r = env.buy(aid, uid)
    assert (r.status_code, r.json()["detail"]) == (403, "password_change_required")
    assert env.artwork(aid).status == ArtworkStatus.published


def test_deactivated_user_cannot_buy(env):
    uid = env.user(is_active=False)
    aid = env.work()
    assert env.buy(aid, uid).status_code == 401
    assert env.artwork(aid).status == ArtworkStatus.published


def test_artist_cannot_buy_their_own_work(env):
    aid = env.work()
    r = env.buy(aid, env.artist_uid)
    assert (r.status_code, r.json()["detail"]) == (403, "You can't buy your own artwork")
    assert env.artwork(aid).status == ArtworkStatus.published and env.orders_for(aid) == []
    # another artist may buy it
    assert env.buy(aid, env.other_artist_uid).status_code == 201


@pytest.mark.parametrize("status", [ArtworkStatus.draft, ArtworkStatus.pending_review,
                                    ArtworkStatus.unlisted, ArtworkStatus.removed])
def test_hidden_works_are_not_found(env, status):
    aid = env.work(status=status)
    r = env.buy(aid, env.user())
    assert (r.status_code, r.json()["detail"]) == (404, "Artwork not found")
    assert env.orders_for(aid) == [] and env.artwork(aid).status == status


def test_unknown_and_deleted_artworks_are_not_found(env):
    uid = env.user()
    assert env.buy(uuid.uuid4(), uid).status_code == 404
    aid = env.work()

    async def delete():
        async with env.h.session() as s:
            await s.execute(update(Artwork).where(Artwork.id == aid).values(deleted_at=func.now()))
            await s.commit()

    env.h.run(delete())
    assert env.buy(aid, uid).status_code == 404


@pytest.mark.parametrize("listing,price", [(ListingType.display, None), (ListingType.auction, None)])
def test_only_fixed_price_works_can_be_bought(env, listing, price):
    aid = env.work(price=price, listing=listing)
    r = env.buy(aid, env.user())
    assert (r.status_code, r.json()["detail"]) == (409, "This artwork is not for sale at a fixed price")
    assert env.artwork(aid).status == ArtworkStatus.published and env.orders_for(aid) == []


def test_sold_work_is_unavailable(env):
    aid = env.work(price=None, listing=ListingType.display, status=ArtworkStatus.sold)
    r = env.buy(aid, env.user())
    assert (r.status_code, r.json()["detail"]) == (409, "This artwork is no longer available")


def test_double_purchase_second_buyer_gets_409(env):
    first, second = env.user("One"), env.user("Two")
    aid = env.work()
    assert env.buy(aid, first).status_code == 201
    r = env.buy(aid, second)
    assert (r.status_code, r.json()["detail"]) == (409, "This artwork is no longer available")
    assert len(env.orders_for(aid)) == 1 and len(env.provider.orders) == 1


def test_partial_unique_index_is_the_safety_net(env):
    """The row lock is the first defence; if a published work somehow still has a live order (an
    admin put it back on sale by hand), the second buyer is refused by the index, not charged."""
    uid, aid, oid, _ = env.start()

    async def republish():
        async with env.h.session() as s:
            await s.execute(update(Artwork).where(Artwork.id == aid).values(status=ArtworkStatus.published))
            await s.commit()

    env.h.run(republish())
    r = env.buy(aid, env.user("Late"))
    assert (r.status_code, r.json()["detail"]) == (409, "This artwork is no longer available")
    assert len(env.orders_for(aid)) == 1 and env.order(oid).status == OrderStatus.pending_payment


def test_repurchase_returns_the_same_pending_order(env):
    uid, aid, oid, rzp = env.start()
    changed = dict(BODY, shipping_name="Asha R", shipping_address=dict(ADDRESS, line1="99 New Street"))
    r = env.buy(aid, uid, changed)
    assert r.status_code == 200, r.text
    assert r.json()["order"]["id"] == str(oid) and r.json()["razorpay"]["order_id"] == rzp
    assert r.json()["order"]["shipping_address"]["line1"] == "99 New Street"
    assert env.order(oid).shipping_name == "Asha R"
    assert len(env.provider.orders) == 1 and len(env.orders_for(aid)) == 1


def test_unconfigured_payments_answer_503_and_reserve_nothing(env):
    app.dependency_overrides[get_payment_provider] = lambda: None
    aid = env.work()
    r = env.buy(aid, env.user())
    assert (r.status_code, r.json()["detail"]) == (503, "Payments are not available yet")
    assert env.artwork(aid).status == ArtworkStatus.published and env.orders_for(aid) == []


def test_get_payment_provider_needs_both_keys(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", None)
    assert get_payment_provider() is None
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "s")
    assert get_payment_provider().key_id == "rzp_test_x"


@pytest.mark.parametrize("error,status", [
    (ProviderUnavailableError("timeout"), 503), (ProviderRejectedError("HTTP 400"), 502),
])
def test_provider_failure_releases_the_reservation(env, error, status):
    uid = env.user()
    aid = env.work()
    env.provider.create_error = error
    r = env.buy(aid, uid)
    assert r.status_code == status
    assert env.artwork(aid).status == ArtworkStatus.published
    (order,) = env.orders_for(aid)
    assert order.status == OrderStatus.cancelled
    # nothing is left in the way: the next buyer (or the same one, later) succeeds
    env.provider.create_error = None
    assert env.buy(aid, env.user("Next")).status_code == 201
    assert env.artwork(aid).status == ArtworkStatus.reserved


def test_provider_answer_that_does_not_match_is_refused(env):
    uid = env.user()
    aid = env.work()
    original = env.provider.create_order

    async def wrong_amount(*, amount_paise, receipt, notes):
        return await original(amount_paise=amount_paise + 1, receipt=receipt, notes=notes)

    env.provider.create_order = wrong_amount
    assert env.buy(aid, uid).status_code == 502
    assert env.artwork(aid).status == ArtworkStatus.published


@pytest.mark.parametrize("change", [
    {"shipping_name": ""}, {"shipping_phone": "12345"}, {"shipping_phone": "abc"},
    {"shipping_phone": "5876543210"}, {"shipping_phone": "+1 98765 43210"}, {"shipping_phone": "987654321012"},
    {"shipping_address": dict(ADDRESS, pincode="41100")}, {"shipping_address": dict(ADDRESS, pincode="4110A1")},
    {"shipping_address": dict(ADDRESS, country="US")}, {"shipping_address": dict(ADDRESS, city="")},
    {"shipping_address": {k: v for k, v in ADDRESS.items() if k != "state"}},
])
def test_shipping_details_are_validated(env, change):
    aid = env.work()
    r = env.buy(aid, env.user(), dict(BODY, **change))
    assert r.status_code == 422
    assert env.artwork(aid).status == ArtworkStatus.published


def test_line2_and_country_are_optional(env):
    address = {k: v for k, v in ADDRESS.items() if k not in ("line2", "country")}
    r = env.buy(env.work(), env.user(), dict(BODY, shipping_address=address))
    assert r.status_code == 201
    assert r.json()["order"]["shipping_address"] == dict(address, line2=None, country="IN")


# ---------------------------------------------------------------- pay

def test_pay_marks_paid_and_sells_the_work(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010)
    r = env.pay(oid, uid, rzp, pay)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "paid" and r.json()["order"]["status"] == "paid"
    assert r.json()["order"]["payment_status"] == "captured" and r.json()["order"]["paid_at"]
    art = env.artwork(aid)
    assert (art.status, art.sold, art.sold_price, art.listing_type, art.price) == (
        ArtworkStatus.sold, True, Decimal(PRICE), ListingType.display, None)
    assert art.sold_at is not None
    assert env.payment(oid).provider_payment_id == pay


def test_pay_is_idempotent(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010)
    first = env.pay(oid, uid, rzp, pay)
    sold_at = env.artwork(aid).sold_at
    again = env.pay(oid, uid, rzp, pay)
    assert (first.status_code, again.status_code) == (200, 200)
    assert env.artwork(aid).sold_at == sold_at and again.json()["order"]["status"] == "paid"


def test_bad_pay_signature_changes_nothing(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010)
    r = env.pay(oid, uid, rzp, pay, signature="0" * 64)
    assert (r.status_code, r.json()["detail"]) == (400, "Payment verification failed")
    # a signature made with the wrong secret, and one for another payment id, are no better
    wrong = hmac_sha256_hex("not-the-secret", f"{rzp}|{pay}".encode())
    assert env.pay(oid, uid, rzp, pay, signature=wrong).status_code == 400
    assert env.pay(oid, uid, rzp, pay, signature=env.provider.sign(rzp, "pay_OTHER")).status_code == 400
    assert env.order(oid).status == OrderStatus.pending_payment
    assert env.artwork(aid).status == ArtworkStatus.reserved


def test_pay_with_another_razorpay_order_id_is_refused(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider("order_SOMEONEELSE", 1600010)
    r = env.pay(oid, uid, "order_SOMEONEELSE", pay)
    assert (r.status_code, r.json()["detail"]) == (400, "The payment details do not match this order")
    assert env.order(oid).status == OrderStatus.pending_payment


def test_payment_that_belongs_to_another_order_is_refused(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider("order_ELSEWHERE", 1600010)  # Razorpay says it is for another order
    r = env.pay(oid, uid, rzp, pay)
    assert r.status_code == 400 and env.order(oid).status == OrderStatus.pending_payment


def test_only_the_buyer_can_pay_an_order(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010)
    assert env.pay(oid, env.user("Mallory"), rzp, pay).status_code == 404
    assert env.pay(oid, env.artist_uid, rzp, pay).status_code == 404
    assert env.pay(uuid.uuid4(), uid, rzp, pay).status_code == 404
    assert env.order(oid).status == OrderStatus.pending_payment


@pytest.mark.parametrize("amount,currency", [(1600009, "INR"), (1, "INR"), (1600010, "USD"), (160001000, "INR")])
def test_pay_refuses_a_different_amount_or_currency(env, amount, currency):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, amount, currency=currency)
    r = env.pay(oid, uid, rzp, pay)
    assert r.status_code == 400
    assert env.order(oid).status == OrderStatus.pending_payment
    assert env.artwork(aid).status == ArtworkStatus.reserved


def test_pay_when_razorpay_is_unreachable_leaves_the_order_pending(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010)
    env.provider.fetch_error = ProviderUnavailableError("timeout")
    r = env.pay(oid, uid, rzp, pay)
    assert r.status_code == 202 and r.json()["state"] == "pending"
    assert r.json()["order"]["status"] == "pending_payment"
    assert env.artwork(aid).status == ArtworkStatus.reserved
    # the webhook then finishes it
    assert env.hook(captured(rzp)).status_code == 200
    assert env.order(oid).status == OrderStatus.paid and env.artwork(aid).status == ArtworkStatus.sold


def test_pay_with_an_authorized_payment_waits(env):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010, status="authorized")
    r = env.pay(oid, uid, rzp, pay)
    assert r.status_code == 202 and env.order(oid).status == OrderStatus.pending_payment


def test_pay_with_a_failed_or_unknown_payment_is_refused(env):
    uid, aid, oid, rzp = env.start()
    failed = env.capture_at_provider(rzp, 1600010, pay_id="pay_BAD", status="failed")
    assert env.pay(oid, uid, rzp, failed).status_code == 400
    assert env.pay(oid, uid, rzp, "pay_NEVERHEARD").status_code == 400
    assert env.order(oid).status == OrderStatus.pending_payment


def test_pay_unconfigured_answers_503(env):
    uid, aid, oid, rzp = env.start()
    app.dependency_overrides[get_payment_provider] = lambda: None
    assert env.pay(oid, uid, rzp, "pay_X", signature="x").status_code == 503


def test_payment_in_flight_at_expiry_is_still_honoured(env):
    """The window passed but the job has not run: a captured payment still wins."""
    uid, aid, oid, rzp = env.start()
    env.expire(oid)
    pay = env.capture_at_provider(rzp, 1600010)
    assert env.pay(oid, uid, rzp, pay).status_code == 200
    assert env.order(oid).status == OrderStatus.paid and env.artwork(aid).status == ArtworkStatus.sold


# ---------------------------------------------------------------- webhook

def test_webhook_unset_secret_answers_503(env):
    app.dependency_overrides[get_webhook_secret] = lambda: None
    assert env.hook(captured("order_X")).status_code == 503


def test_webhook_rejects_a_missing_or_bad_signature_before_parsing(env):
    uid, aid, oid, rzp = env.start()
    payload = captured(rzp)
    assert env.hook(payload, sign=False).status_code == 401
    assert env.hook(payload, secret="wrong").status_code == 401
    # signed correctly, then the body altered by one byte
    body = json.dumps(payload).encode()
    signature = hmac_sha256_hex(WHSEC, body)
    r = env.c.post(WEBHOOK, content=body.replace(b"1600010", b"1"),
                   headers={"X-Razorpay-Signature": signature, "X-Razorpay-Event-Id": "e"})
    assert r.status_code == 401
    # garbage is rejected on the signature, never parsed
    assert env.hook(None, raw=b"not json", sign=False).status_code == 401
    assert env.order(oid).status == OrderStatus.pending_payment and env.events() == []


def test_signed_but_unreadable_body_is_400(env):
    assert env.hook(None, raw=b"not json").status_code == 400
    assert env.hook(None, raw=b'["a list"]').status_code == 400
    assert env.events() == []


def test_webhook_signature_compare_is_constant_time():
    import inspect
    assert "compare_digest" in inspect.getsource(pp.signatures_match)


def test_captured_webhook_pays_and_sells(env):
    uid, aid, oid, rzp = env.start()
    r = env.hook(captured(rzp))
    assert r.status_code == 200 and r.json() == {"status": "processed", "outcome": "paid"}
    order, art = env.order(oid), env.artwork(aid)
    assert order.status == OrderStatus.paid and order.paid_at is not None
    assert (art.status, art.sold, art.sold_price) == (ArtworkStatus.sold, True, Decimal(PRICE))
    payment = env.payment(oid)
    assert payment.status == PaymentStatus.captured and payment.provider_payment_id == "pay_OK1"
    # nothing personal from the delivery is kept
    assert "private@buyer.test" not in json.dumps(payment.raw_payload) and "contact" not in payment.raw_payload
    (event,) = env.events()
    assert (event.event_id, event.event_type, event.outcome) == ("evt_1", "payment.captured", "paid")


def test_order_paid_event_also_pays(env):
    uid, aid, oid, rzp = env.start()
    payload = captured(rzp, event="order.paid")
    payload["payload"]["order"] = {"entity": {"id": rzp, "amount_paid": 1600010, "status": "paid"}}
    assert env.hook(payload).status_code == 200
    assert env.order(oid).status == OrderStatus.paid


def test_webhook_replay_is_idempotent(env):
    uid, aid, oid, rzp = env.start()
    assert env.hook(captured(rzp)).json()["outcome"] == "paid"
    sold_at = env.artwork(aid).sold_at
    again = env.hook(captured(rzp))
    assert again.status_code == 200 and again.json() == {"status": "duplicate", "outcome": "duplicate"}
    assert len(env.events()) == 1 and env.artwork(aid).sold_at == sold_at
    # the same capture announced again under another event id changes nothing either
    other = env.hook(captured(rzp, event="order.paid"), event_id="evt_2")
    assert other.json()["outcome"] == "already_paid"
    assert env.artwork(aid).sold_at == sold_at and env.order(oid).status == OrderStatus.paid


def test_replay_without_an_event_id_header_is_still_deduplicated(env):
    uid, aid, oid, rzp = env.start()
    body = json.dumps(captured(rzp)).encode()
    headers = {"X-Razorpay-Signature": hmac_sha256_hex(WHSEC, body)}
    assert env.c.post(WEBHOOK, content=body, headers=headers).json()["outcome"] == "paid"
    assert env.c.post(WEBHOOK, content=body, headers=headers).json()["status"] == "duplicate"


@pytest.mark.parametrize("change,outcome", [
    ({"amount": 1600009}, "anomaly_amount_mismatch"),
    ({"amount": 100}, "anomaly_amount_mismatch"),
    ({"currency": "USD"}, "anomaly_amount_mismatch"),
    ({"amount": 1600010.0}, "anomaly_bad_amount"),
    ({"amount": "1600010"}, "anomaly_bad_amount"),
])
def test_webhook_amount_or_currency_mismatch_is_an_anomaly_not_a_payment(env, change, outcome):
    uid, aid, oid, rzp = env.start()
    payload = captured(rzp)
    payload["payload"]["payment"]["entity"].update(change)
    r = env.hook(payload)
    assert r.status_code == 200 and r.json()["outcome"] == outcome
    assert env.order(oid).status == OrderStatus.pending_payment
    assert env.artwork(aid).status == ArtworkStatus.reserved
    assert env.payment(oid).status == PaymentStatus.created
    (event,) = env.events()
    assert event.outcome == outcome and event.detail["payment_id"] == "pay_OK1"


def test_second_payment_for_a_paid_order_is_flagged(env):
    uid, aid, oid, rzp = env.start()
    env.hook(captured(rzp))
    r = env.hook(captured(rzp, pay_id="pay_SECOND"), event_id="evt_dup")
    assert r.json()["outcome"] == "anomaly_duplicate_capture"
    assert env.payment(oid).provider_payment_id == "pay_OK1"
    assert env.events()[-1].detail["payment_id"] == "pay_SECOND"


def test_failed_payment_is_recorded_and_the_order_waits(env):
    uid, aid, oid, rzp = env.start()
    failed = {"event": "payment.failed", "payload": {"payment": {"entity": {
        "id": "pay_F", "order_id": rzp, "amount": 1600010, "currency": "INR", "status": "failed"}}}}
    assert env.hook(failed).status_code == 200
    assert env.payment(oid).status == PaymentStatus.failed
    assert env.order(oid).status == OrderStatus.pending_payment and env.artwork(aid).status == ArtworkStatus.reserved
    # the buyer retries on the same Razorpay order and succeeds
    assert env.hook(captured(rzp, pay_id="pay_RETRY"), event_id="evt_ok").json()["outcome"] == "paid"
    assert env.payment(oid).status == PaymentStatus.captured


def test_unknown_order_and_unhandled_events_are_acknowledged(env):
    assert env.hook(captured("order_NOPE")).json()["outcome"] == "unknown_order"
    other = env.hook({"event": "payment.authorized", "payload": {}}, event_id="e2")
    assert other.status_code == 200 and other.json() == {"status": "ignored", "outcome": "ignored_event"}
    assert env.hook({"event": "payment.captured", "payload": {}}, event_id="e3").status_code == 200


def test_refund_marks_refunded_and_never_republishes(env):
    uid, aid, oid, rzp = env.start()
    env.hook(captured(rzp))
    r = env.hook(refund_event(), event_id="evt_r")
    assert r.json()["outcome"] == "refunded"
    assert env.order(oid).status == OrderStatus.refunded
    assert env.payment(oid).status == PaymentStatus.refunded
    art = env.artwork(aid)
    assert art.status == ArtworkStatus.sold and art.sold  # the admin decides what happens next
    assert env.hook(refund_event(), event_id="evt_r").json()["status"] == "duplicate"


def test_partial_refund_changes_nothing(env):
    uid, aid, oid, rzp = env.start()
    env.hook(captured(rzp))
    assert env.hook(refund_event(amount=1000), event_id="evt_p").json()["outcome"] == "partial_refund_ignored"
    assert env.order(oid).status == OrderStatus.paid


def test_refund_of_a_fulfilled_order(env):
    uid, aid, oid, rzp = env.start()
    env.hook(captured(rzp))

    async def go():
        async with env.h.session() as s:
            await orders_service.fulfil_order(s, oid)

    env.h.run(go())
    env.hook(refund_event(), event_id="evt_r")
    assert env.order(oid).status == OrderStatus.refunded


def test_refund_for_unknown_payment_is_recorded_as_anomaly(env):
    r = env.hook(refund_event(pay_id="pay_UNKNOWN"))
    assert r.status_code == 200 and r.json()["outcome"] == "anomaly_unknown_refund"


def test_no_secrets_or_payload_in_logs(env, caplog):
    uid, aid, oid, rzp = env.start()
    pay = env.capture_at_provider(rzp, 1600010, pay_id="pay_LOG")
    signature = env.provider.sign(rzp, pay)
    with caplog.at_level(logging.DEBUG):
        env.pay(oid, uid, rzp, pay, signature="bad-signature-value")
        env.pay(oid, uid, rzp, pay, signature=signature)
        env.hook(captured(rzp, amount=1), event_id="evt_log")
    text = " ".join(r.getMessage() for r in caplog.records)
    for secret in (WHSEC, env.provider.secret, "bad-signature-value", signature, "private@buyer.test",
                   "+919876543210"):
        assert secret not in text


# ---------------------------------------------------------------- expiry (rule 19)

def run_job(env, now=None):
    async def go():
        async with env.h.session() as s:
            return await orders_service.expire_unpaid_orders(s, now)

    return env.h.run(go())


def test_expiry_job_releases_only_what_is_due(env):
    _, a1, o1, _ = env.start()
    _, a2, o2, _ = env.start()
    _, a3, o3, rzp3 = env.start()
    env.hook(captured(rzp3))
    env.expire(o1)
    env.expire(o3)  # already paid: untouched
    assert run_job(env) == 1
    assert (env.order(o1).status, env.artwork(a1).status) == (OrderStatus.cancelled, ArtworkStatus.published)
    assert (env.order(o2).status, env.artwork(a2).status) == (OrderStatus.pending_payment, ArtworkStatus.reserved)
    assert (env.order(o3).status, env.artwork(a3).status) == (OrderStatus.paid, ArtworkStatus.sold)
    assert run_job(env) == 0  # idempotent


def test_expiry_job_uses_the_thirty_minute_window(env):
    _, aid, oid, _ = env.start()
    due = env.order(oid).payment_due_at.replace(tzinfo=timezone.utc)
    assert run_job(env, now=due - timedelta(seconds=1)) == 0
    assert run_job(env, now=due) == 1
    assert env.artwork(aid).status == ArtworkStatus.published


def test_released_work_can_be_bought_by_someone_else(env):
    _, aid, oid, _ = env.start()
    env.expire(oid)
    run_job(env)
    assert env.buy(aid, env.user("Next")).status_code == 201
    assert [o.status for o in env.orders_for(aid)].count(OrderStatus.pending_payment) == 1


def test_expiry_leaves_a_work_the_admin_moved_alone(env):
    _, aid, oid, _ = env.start()

    async def unlist():
        async with env.h.session() as s:
            await s.execute(update(Artwork).where(Artwork.id == aid).values(status=ArtworkStatus.unlisted))
            await s.commit()

    env.h.run(unlist())
    env.expire(oid)
    run_job(env)
    assert env.order(oid).status == OrderStatus.cancelled and env.artwork(aid).status == ArtworkStatus.unlisted


def test_lazy_expiry_when_the_artwork_is_read(env):
    uid, aid, oid, _ = env.start()
    slug = env.artwork(aid).slug
    app.dependency_overrides[orders_get_optional()] = lambda: env.get(User, uid)
    assert env.c.get(f"{API}/artworks/{slug}").json()["status"] == "reserved"
    env.expire(oid)
    assert env.c.get(f"{API}/artworks/{slug}").json()["status"] == "published"
    assert env.order(oid).status == OrderStatus.cancelled


def orders_get_optional():
    from app.api.deps import get_optional_user
    return get_optional_user


def test_lazy_expiry_when_the_buyer_reads_orders(env):
    uid, aid, oid, _ = env.start()
    env.expire(oid)
    r = env.c.get(f"{API}/me/orders/{oid}", headers=env.headers(uid))
    assert r.json()["status"] == "cancelled" and env.artwork(aid).status == ArtworkStatus.published


def test_lazy_expiry_when_another_buyer_purchases(env):
    uid, aid, oid, _ = env.start()
    env.expire(oid)
    r = env.buy(aid, env.user("Next"))
    assert r.status_code == 201 and env.order(oid).status == OrderStatus.cancelled


def test_the_buyer_can_start_again_after_their_own_order_expired(env):
    uid, aid, oid, rzp = env.start()
    env.expire(oid)
    r = env.buy(aid, uid)
    assert r.status_code == 201 and r.json()["order"]["id"] != str(oid)
    assert r.json()["razorpay"]["order_id"] != rzp


def test_scheduler_cycle_runs_the_job(env):
    from app import jobs

    _, aid, oid, _ = env.start()
    env.expire(oid)

    async def go():
        return await jobs.run_expire_unpaid_orders(env.h.engine, env.h.maker)

    assert env.h.run(go()) == 1 and env.artwork(aid).status == ArtworkStatus.published


def test_scheduler_loop_survives_a_failing_cycle(env, monkeypatch):
    from app import jobs

    calls = []

    async def flaky(engine, maker):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database blip")
        return 0

    monkeypatch.setattr(jobs, "run_expire_unpaid_orders", flaky)
    monkeypatch.setattr(jobs, "FIRST_RUN_DELAY_SECONDS", 0)
    monkeypatch.setattr(jobs, "EXPIRE_UNPAID_ORDERS_INTERVAL_SECONDS", 0.01)

    async def go():
        task = jobs.start_scheduler(env.h.engine, env.h.maker)
        await asyncio.sleep(0.2)
        await jobs.stop_scheduler(task)

    env.h.run(go())
    assert len(calls) >= 2


# ---------------------------------------------------------------- late payments

def expire_and_run(env, oid):
    env.expire(oid)
    run_job(env)
    assert env.order(oid).status == OrderStatus.cancelled


def needs_refund(env):
    async def go():
        async with env.h.session() as s:
            return [(o.id, p.provider_payment_id) for o, p in await orders_service.orders_needing_refund(s)]

    return env.h.run(go())


@pytest.mark.parametrize("via", ["webhook", "pay"])
def test_late_payment_revives_when_the_work_is_still_free(env, via):
    uid, aid, oid, rzp = env.start()
    expire_and_run(env, oid)
    if via == "webhook":
        assert env.hook(captured(rzp)).json()["outcome"] == "revived"
    else:
        pay = env.capture_at_provider(rzp, 1600010)
        assert env.pay(oid, uid, rzp, pay).status_code == 200
    order, art = env.order(oid), env.artwork(aid)
    assert order.status == OrderStatus.paid and order.paid_at is not None
    assert (art.status, art.sold, art.sold_price) == (ArtworkStatus.sold, True, Decimal(PRICE))
    assert needs_refund(env) == []


@pytest.mark.parametrize("via", ["webhook", "pay"])
def test_late_payment_needs_a_refund_when_someone_else_has_the_work(env, via):
    uid, aid, oid, rzp = env.start()
    expire_and_run(env, oid)
    assert env.buy(aid, env.user("Quick")).status_code == 201  # someone else reserved it meanwhile
    if via == "webhook":
        assert env.hook(captured(rzp)).json()["outcome"] == "needs_refund"
    else:
        pay = env.capture_at_provider(rzp, 1600010)
        r = env.pay(oid, uid, rzp, pay)
        assert r.status_code == 409 and "we will refund you" in r.json()["detail"].lower()
    assert env.order(oid).status == OrderStatus.cancelled
    assert env.payment(oid).status == PaymentStatus.captured  # the payment stays on record
    assert needs_refund(env) == [(oid, "pay_OK1")]
    assert env.artwork(aid).status == ArtworkStatus.reserved  # the other buyer's reservation stands


def test_late_payment_needs_a_refund_when_the_work_was_sold_or_withdrawn(env):
    for status in (ArtworkStatus.sold, ArtworkStatus.unlisted):
        uid, aid, oid, rzp = env.start()
        expire_and_run(env, oid)

        async def move(aid=aid, status=status):
            async with env.h.session() as s:
                await s.execute(update(Artwork).where(Artwork.id == aid).values(status=status))
                await s.commit()

        env.h.run(move())
        assert env.hook(captured(rzp, pay_id=f"pay_{status.value}"), event_id=f"e_{status.value}"
                        ).json()["outcome"] == "needs_refund"
        assert env.artwork(aid).status == status
    assert len(needs_refund(env)) == 2


def test_refunding_a_needs_refund_order_clears_the_flag(env):
    uid, aid, oid, rzp = env.start()
    expire_and_run(env, oid)
    env.buy(aid, env.user("Quick"))
    env.hook(captured(rzp))
    assert needs_refund(env) == [(oid, "pay_OK1")]
    assert env.hook(refund_event(), event_id="evt_r").json()["outcome"] == "refunded"
    assert needs_refund(env) == [] and env.order(oid).status == OrderStatus.cancelled
    assert env.payment(oid).status == PaymentStatus.refunded


def test_late_payment_amount_mismatch_never_revives(env):
    uid, aid, oid, rzp = env.start()
    expire_and_run(env, oid)
    assert env.hook(captured(rzp, amount=5)).json()["outcome"] == "anomaly_amount_mismatch"
    assert env.order(oid).status == OrderStatus.cancelled and env.artwork(aid).status == ArtworkStatus.published


# ---------------------------------------------------------------- reads

def test_me_orders_show_only_my_orders_with_shipping_and_payment(env):
    uid, aid, oid, rzp = env.start()
    other, _, other_oid, _ = env.start()
    r = env.c.get(f"{API}/me/orders", headers=env.headers(uid))
    assert r.status_code == 200 and r.json()["next_cursor"] is None
    (item,) = r.json()["items"]
    assert item["id"] == str(oid) and item["shipping_address"] == ADDRESS
    assert item["payment_status"] == "created" and item["amount"] == PRICE
    one = env.c.get(f"{API}/me/orders/{oid}", headers=env.headers(uid))
    assert one.status_code == 200 and one.json() == item
    text = one.text.lower()
    assert "order_fake" not in text and "provider" not in text and "secret" not in text
    # never someone else's order
    assert env.c.get(f"{API}/me/orders/{other_oid}", headers=env.headers(uid)).status_code == 404
    assert env.c.get(f"{API}/me/orders/{uuid.uuid4()}", headers=env.headers(uid)).status_code == 404
    assert env.c.get(f"{API}/me/orders/{oid}", headers=env.headers(env.artist_uid)).status_code == 404
    assert env.c.get(f"{API}/me/orders").status_code == 401


def test_me_orders_paginate(env):
    uid = env.user()
    ids = []
    for n in range(3):
        aid = env.work()
        oid = env.buy(aid, uid).json()["order"]["id"]
        ids.append(oid)

        async def stamp(oid=oid, n=n):  # SQLite's now() has one-second resolution
            async with env.h.session() as s:
                await s.execute(update(Order).where(Order.id == uuid.UUID(oid)).values(
                    created_at=datetime(2026, 1, 1, 0, 0, n, 5, tzinfo=timezone.utc)))
                await s.commit()

        env.h.run(stamp())
    seen, cursor = [], None
    for _ in range(3):
        url = f"{API}/me/orders?limit=2" + (f"&cursor={cursor}" if cursor else "")
        page = env.c.get(url, headers=env.headers(uid)).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(ids) and len(seen) == 3
    assert env.c.get(f"{API}/me/orders?cursor=junk", headers=env.headers(uid)).status_code == 400


def test_must_change_password_user_cannot_read_orders(env):
    uid = env.user(must_change_password=True)
    assert env.c.get(f"{API}/me/orders", headers=env.headers(uid)).status_code == 403


def test_artist_sees_sales_without_the_buyer(env):
    buyer = env.user("Priya Secret", email=None) if False else env.user("Priya Secret")
    _, aid, oid, rzp = env.start(uid=buyer)
    mine = env.c.get(f"{API}/studio/orders", headers=env.headers(env.artist_uid))
    assert mine.json() == {"items": [], "next_cursor": None}  # unpaid orders are not sales yet
    env.hook(captured(rzp))
    r = env.c.get(f"{API}/studio/orders", headers=env.headers(env.artist_uid))
    assert r.status_code == 200
    (item,) = r.json()["items"]
    assert item["status"] == "paid" and item["amount"] == PRICE
    assert item["artwork"]["title"] == "Niyantran" and item["order_number"].startswith("CNV-")
    assert set(item) == {"order_number", "status", "amount", "currency", "artwork", "created_at",
                         "paid_at", "fulfilled_at"}
    text = r.text
    buyer_row = env.get(User, buyer)
    for private in ("Priya Secret", "Asha Rao", "9876543210", "12 MG Road", "411001", "Pune",
                    buyer_row.email, str(buyer), "shipping"):
        assert private not in text
    # another artist sees nothing of it; a non-artist is refused
    assert env.c.get(f"{API}/studio/orders", headers=env.headers(env.other_artist_uid)).json()["items"] == []
    assert env.c.get(f"{API}/studio/orders", headers=env.headers(buyer)).status_code == 403
    assert env.c.get(f"{API}/studio/orders").status_code == 401


def test_artist_orders_hide_cancelled_and_show_refunded(env):
    _, a1, o1, _ = env.start()
    _, a2, o2, rzp2 = env.start()
    env.expire(o1)
    run_job(env)
    env.hook(captured(rzp2))
    env.hook(refund_event(), event_id="r")
    items = env.c.get(f"{API}/studio/orders", headers=env.headers(env.artist_uid)).json()["items"]
    assert [i["status"] for i in items] == ["refunded"]


# ---------------------------------------------------------------- state machine and constraints

def test_fulfil_and_cancel(env):
    uid, aid, oid, rzp = env.start()

    async def run(fn, *a):
        async with env.h.session() as s:
            return await fn(s, *a)

    with pytest.raises(orders_service.OrderError) as err:
        env.h.run(run(orders_service.fulfil_order, oid))
    assert err.value.status_code == 409  # not paid yet
    env.hook(captured(rzp))
    with pytest.raises(orders_service.OrderError):
        env.h.run(run(orders_service.cancel_pending_order, oid))  # paid orders are refunded, not cancelled
    done = env.h.run(run(orders_service.fulfil_order, oid))
    assert done.status == OrderStatus.fulfilled and done.fulfilled_at is not None
    with pytest.raises(orders_service.OrderError):
        env.h.run(run(orders_service.fulfil_order, oid))
    with pytest.raises(orders_service.OrderError) as missing:
        env.h.run(run(orders_service.fulfil_order, uuid.uuid4()))
    assert missing.value.status_code == 404


def test_admin_cancel_releases_the_work(env):
    uid, aid, oid, rzp = env.start()

    async def go():
        async with env.h.session() as s:
            return await orders_service.cancel_pending_order(s, oid)

    assert env.h.run(go()).status == OrderStatus.cancelled
    assert env.artwork(aid).status == ArtworkStatus.published
    assert env.buy(aid, env.user("Next")).status_code == 201


def test_one_live_order_per_artwork_index(env):
    uid, aid, oid, _ = env.start()

    def clone(status):
        return Order(order_number=f"X-{uuid.uuid4().hex[:8]}", buyer_id=uid, artwork_id=aid,
                     artist_id=env.artist, source=OrderSource.direct, status=status, amount=Decimal("1"))

    for live in (OrderStatus.pending_payment, OrderStatus.paid, OrderStatus.fulfilled):
        with pytest.raises(IntegrityError):
            env.add(clone(live))
    for dead in (OrderStatus.cancelled, OrderStatus.refunded):
        env.add(clone(dead))  # any number of non-live orders is fine


def test_order_check_constraints(env):
    uid = env.user()
    aid = env.work()
    base = dict(buyer_id=uid, artwork_id=aid, artist_id=env.artist)
    with pytest.raises(IntegrityError):  # an auction order must name its auction
        env.add(Order(order_number="A1", source=OrderSource.auction, amount=Decimal("5"), **base))
    with pytest.raises(IntegrityError):
        env.add(Order(order_number="A2", source=OrderSource.direct, amount=Decimal("0"), **base))
    env.add(Order(order_number="A3", source=OrderSource.auction, auction_id=uuid.uuid4(),
                  status=OrderStatus.cancelled, amount=Decimal("5"), **base))


def test_provider_ref_and_event_ids_are_unique(env):
    uid, aid, oid, rzp = env.start()
    uid2, aid2, oid2, _ = env.start()
    with pytest.raises(IntegrityError):
        env.add(PaymentEvent(provider="razorpay", event_id="same", event_type="a", outcome="x"),
                PaymentEvent(provider="razorpay", event_id="same", event_type="b", outcome="y"))

    async def clash():
        async with env.h.session() as s:
            await s.execute(update(Payment).where(Payment.order_id == oid2).values(provider_ref=rzp))
            await s.commit()

    with pytest.raises(IntegrityError):
        env.h.run(clash())


def test_orders_are_not_removable_with_their_buyer_or_artwork(env):
    uid, aid, oid, _ = env.start()

    async def delete_artwork():
        async with env.h.session() as s:
            await s.delete(await s.get(Artwork, aid))
            await s.commit()

    with pytest.raises(IntegrityError):
        env.h.run(delete_artwork())


# ---------------------------------------------------------------- the real Razorpay client (stubbed HTTP)

def razorpay_client(handler):
    return pp.RazorpayProvider("rzp_test_key", "key-secret", transport=httpx.MockTransport(handler))


def test_create_order_request_and_response():
    seen = {}

    def handler(request: httpx.Request):
        seen["method"], seen["path"], seen["body"] = request.method, request.url.path, json.loads(request.content)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"id": "order_ABC123", "amount": 1600010, "currency": "INR",
                                         "status": "created"})

    created = asyncio.run(razorpay_client(handler).create_order(
        amount_paise=1600010, receipt="CNV-1", notes={"order_id": "x"}))
    assert created == pp.ProviderOrder("order_ABC123", 1600010, "INR")
    assert (seen["method"], seen["path"]) == ("POST", "/v1/orders")
    assert seen["body"] == {"amount": 1600010, "currency": "INR", "receipt": "CNV-1", "notes": {"order_id": "x"}}
    assert isinstance(seen["body"]["amount"], int) and seen["auth"].startswith("Basic ")


def test_fetch_payment_parses_integer_paise():
    def handler(request):
        assert request.url.path == "/v1/payments/pay_ABC"
        return httpx.Response(200, json={"id": "pay_ABC", "order_id": "order_X", "status": "captured",
                                         "amount": 1600010, "currency": "INR"})

    got = asyncio.run(razorpay_client(handler).fetch_payment("pay_ABC"))
    assert got == ProviderPayment("pay_ABC", "order_X", "captured", 1600010, "INR")


@pytest.mark.parametrize("response,error", [
    (httpx.Response(500, json={}), ProviderUnavailableError),
    (httpx.Response(429, json={}), ProviderUnavailableError),
    (httpx.Response(200, content=b"<html>"), ProviderUnavailableError),
    (httpx.Response(400, json={"error": {}}), ProviderRejectedError),
    (httpx.Response(401, json={"error": {}}), ProviderRejectedError),
    (httpx.Response(404, json={}), ProviderPaymentNotFoundError),
    (httpx.Response(200, json={"id": "pay_ABC", "amount": 12.5, "status": "captured"}), ProviderRejectedError),
    (httpx.Response(200, json={"id": "pay_OTHER", "amount": 100, "status": "captured"}), ProviderRejectedError),
])
def test_fetch_payment_error_mapping(response, error):
    with pytest.raises(error):
        asyncio.run(razorpay_client(lambda request: response).fetch_payment("pay_ABC"))


def test_network_errors_and_timeouts_mean_unavailable():
    def boom(request):
        raise httpx.ConnectTimeout("slow")

    with pytest.raises(ProviderUnavailableError):
        asyncio.run(razorpay_client(boom).create_order(amount_paise=100, receipt="r", notes={}))
    assert pp.TIMEOUT.read == 10.0 and pp.TIMEOUT.connect == 5.0


def test_malformed_payment_ids_never_reach_the_url():
    called = []
    provider = razorpay_client(lambda request: called.append(request) or httpx.Response(200, json={}))
    for bad in ("../orders", "pay_x/../y", "x", "pay_", "pay_a b"):
        with pytest.raises(ProviderPaymentNotFoundError):
            asyncio.run(provider.fetch_payment(bad))
    assert called == []


def test_known_signature_vectors():
    # Razorpay's documented scheme: hex HMAC-SHA256, order_id|payment_id with the key secret.
    expected = hmac_sha256_hex("secret", b"order_1|pay_1")
    assert pp.checkout_signature_valid("secret", "order_1", "pay_1", expected)
    assert not pp.checkout_signature_valid("secret", "order_1", "pay_2", expected)
    assert not pp.checkout_signature_valid("secret", "order_1", "pay_1", "")
    assert pp.webhook_signature_valid("w", b'{"a":1}', hmac_sha256_hex("w", b'{"a":1}'))
    assert not pp.webhook_signature_valid("w", b'{"a": 1}', hmac_sha256_hex("w", b'{"a":1}'))
    assert not pp.webhook_signature_valid("w", b"{}", None)


@pytest.mark.parametrize("sent", ["9876543210", "+91 98765 43210", "919876543210", "09876543210",
                                  "+91-98765-43210", "98765 43210"])
def test_indian_mobile_numbers_are_normalised(env, sent):
    r = env.buy(env.work(), env.user(), dict(BODY, shipping_phone=sent))
    assert r.status_code == 201 and r.json()["order"]["shipping_phone"] == "+919876543210"


def test_order_artwork_carries_artist_display_name(env):
    uid, aid, oid, _ = env.start()
    art = env.c.get(f"{API}/me/orders/{oid}", headers=env.headers(uid)).json()["artwork"]
    assert art["artist"] == {"display_name": "Elena Frost"} and art["artist_name"] == "Elena Frost"


def test_artwork_page_says_when_the_work_is_reserved_by_me(env):
    from app.api.deps import get_optional_user

    uid, aid, oid, _ = env.start()
    slug = env.artwork(aid).slug
    other = env.user("Other")
    for who, mine, pending in [(uid, True, str(oid)), (other, False, None), (None, False, None)]:
        user = env.get(User, who) if who else None
        app.dependency_overrides[get_optional_user] = lambda user=user: user
        body = env.c.get(f"{API}/artworks/{slug}").json()
        assert (body["status"], body["reserved_by_me"], body["pending_order_id"]) == ("reserved", mine, pending)


# ---------------------------------------------------------------- deactivated artist

def set_artist_active(env, active):
    async def go():
        async with env.h.session() as s:
            await s.execute(update(User).where(User.id == env.artist_uid).values(is_active=active))
            await s.commit()

    env.h.run(go())


def test_deactivated_artists_work_cannot_be_bought_by_id(env):
    buyer, aid = env.user(), env.work()
    set_artist_active(env, False)
    r = env.buy(aid, buyer)
    unknown = env.buy(uuid.uuid4(), buyer)
    assert (r.status_code, r.json()) == (unknown.status_code, unknown.json()) == (
        404, {"detail": "Artwork not found"})
    assert env.orders_for(aid) == [] and env.provider.orders == []
    assert env.artwork(aid).status == ArtworkStatus.published

    set_artist_active(env, True)
    assert env.buy(aid, buyer).status_code == 201


def test_pending_order_cannot_be_resumed_once_the_artist_is_deactivated(env):
    buyer, aid, oid, _ = env.start()
    set_artist_active(env, False)
    r = env.buy(aid, buyer)
    assert r.status_code == 404 and r.json()["detail"] == "Artwork not found"
    assert "razorpay" not in r.json() and len(env.provider.orders) == 1
    # left for the expiry job, not cancelled here: a payment may be in flight
    assert env.order(oid).status == OrderStatus.pending_payment


@pytest.mark.parametrize("via", ["webhook", "pay"])
def test_payment_on_a_live_order_is_recorded_though_the_artist_is_deactivated(env, via):
    buyer, aid, oid, rzp = env.start()
    set_artist_active(env, False)
    if via == "webhook":
        assert env.hook(captured(rzp)).json()["outcome"] == "paid"
    else:
        env.capture_at_provider(rzp, 1600010)
        assert env.pay(oid, buyer, rzp, "pay_OK1").status_code == 200
    assert env.order(oid).status == OrderStatus.paid
    assert env.payment(oid).status == PaymentStatus.captured
    assert env.artwork(aid).status == ArtworkStatus.sold


@pytest.mark.parametrize("via", ["webhook", "pay"])
def test_late_payment_for_a_deactivated_artist_is_not_revived_but_needs_a_refund(env, via):
    buyer, aid, oid, rzp = env.start()
    expire_and_run(env, oid)
    set_artist_active(env, False)
    if via == "webhook":
        assert env.hook(captured(rzp)).json()["outcome"] == "needs_refund"
    else:
        env.capture_at_provider(rzp, 1600010)
        r = env.pay(oid, buyer, rzp, "pay_OK1")
        assert r.status_code == 409 and r.json()["detail"] == orders_service.EXPIRED_PAID
    assert env.order(oid).status == OrderStatus.cancelled
    assert env.payment(oid).status == PaymentStatus.captured
    assert env.artwork(aid).status == ArtworkStatus.published
    assert needs_refund(env) == [(oid, "pay_OK1")]
