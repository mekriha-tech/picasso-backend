"""Shipping-quote races that only a real Postgres can prove (issue #102). Same setup as
tests/test_orders_postgres.py: ORDERS_TEST_POSTGRES_URL must point at a THROWAWAY database
migrated to head."""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models.artwork import Artwork, ArtworkStatus
from app.models.order import Order, OrderStatus, Payment, PaymentStatus
from app.models.shipping_quote import ShippingQuote
from app.models.user import User
from app.services import orders as orders_service
from app.services import quote_state, razorpay_webhook
from app.services import shipping_quotes as sq
from tests.test_orders_postgres import (  # noqa: F401
    DETAILS, URL, buy, fresh_provider, pytestmark, run, seed,
)

ADDRESS = {"line1": "1 Baker St", "line2": None, "city": "London", "state": None,
           "postal_code": "NW1", "country": "GB"}


async def make_quote(maker, artwork, buyer, status="quoted", shipping="4500.50", price="16000.10"):
    async with maker() as s:
        q = ShippingQuote(
            buyer_id=buyer, artwork_id=artwork, status=status, shipping_name="Jane",
            shipping_phone="+447700900123", shipping_address=ADDRESS, country="GB")
        if status == "quoted":
            q.artwork_price, q.shipping_amount = Decimal(price), Decimal(shipping)
            q.quoted_at = datetime.now(timezone.utc)
            q.expires_at = q.quoted_at + timedelta(days=7)
        s.add(q)
        await s.commit()
        return q.id


async def pay_quote(maker, provider, buyer, quote):
    async with maker() as s:
        try:
            result, checkout = await sq.order_quote(
                s, user_id=buyer, quote_id=quote, accept_duties=True, provider=provider)
            return "ok", str(result.order.id), checkout.order_id, checkout.amount
        except sq.QuoteError as exc:
            return exc.status_code, exc.detail, None, None


def test_double_clicking_pay_makes_one_order_and_one_razorpay_order():
    async def go(engine, maker):
        art, _, (buyer,) = await seed(maker)
        quote = await make_quote(maker, art, buyer)
        provider = fresh_provider()
        results = await asyncio.gather(*[pay_quote(maker, provider, buyer, quote) for _ in range(6)])
        async with maker() as s:
            orders = (await s.execute(select(Order).where(Order.artwork_id == art))).scalars().all()
        return results, orders, provider

    results, orders, provider = run(go)
    assert all(r[0] == "ok" for r in results), results
    # like domestic checkout, parallel clicks may open extra (unused) Razorpay orders; one is stored
    assert len(orders) == 1 and all(o["amount"] == 2050060 for o in provider.orders)
    assert len({r[2] for r in results}) == 1
    assert {r[1] for r in results} == {str(orders[0].id)}
    assert {r[3] for r in results} == {2050060}
    assert orders[0].amount == Decimal("20500.60") and orders[0].shipping_amount == Decimal("4500.50")


def test_a_quote_payer_and_a_domestic_buyer_race_for_one_artwork():
    async def go(engine, maker):
        art, _, (overseas, domestic) = await seed(maker, buyers=2)
        quote = await make_quote(maker, art, overseas)
        provider = fresh_provider()
        results = await asyncio.gather(
            pay_quote(maker, provider, overseas, quote), buy(maker, provider, art, domestic))
        async with maker() as s:
            live = (await s.execute(select(func.count()).select_from(Order).where(
                Order.artwork_id == art, Order.status == OrderStatus.pending_payment))).scalar()
        return results, live, len(provider.orders)

    results, live, provider_orders = run(go)
    assert sorted(r[0] == "ok" for r in results) == [False, True]
    assert live == 1 and provider_orders == 1


def test_the_same_buyer_paying_a_quote_and_buying_domestically_gets_one_order():
    async def go(engine, maker):
        art, _, (buyer,) = await seed(maker)
        quote = await make_quote(maker, art, buyer)
        provider = fresh_provider()
        results = await asyncio.gather(
            pay_quote(maker, provider, buyer, quote), buy(maker, provider, art, buyer))
        async with maker() as s:
            orders = (await s.execute(select(Order).where(Order.artwork_id == art))).scalars().all()
        return results, orders

    results, orders = run(go)  # must neither deadlock nor create two orders
    assert len(orders) == 1 and sum(r[0] == "ok" for r in results) >= 1


def test_double_submitted_requests_and_the_open_limit():
    async def go(engine, maker):
        art, _, (buyer,) = await seed(maker)

        async def ask(artwork):
            async with maker() as s:
                try:
                    _, created = await sq.request_quote(
                        s, user_id=buyer, artwork_id=artwork, name="Jane",
                        phone="+447700900123", address=ADDRESS)
                    return created
                except sq.QuoteError as exc:
                    return exc.status_code

        same = await asyncio.gather(*[ask(art) for _ in range(6)])
        arts = [(await seed(maker))[0] for _ in range(8)]
        many = await asyncio.gather(*[ask(a) for a in arts])
        async with maker() as s:
            open_count = (await s.execute(select(func.count()).select_from(ShippingQuote).where(
                ShippingQuote.buyer_id == buyer))).scalar()
        return same, many, open_count

    same, many, open_count = run(go)
    assert same.count(True) == 1 and all(r in (True, False) for r in same)
    assert open_count == 5 and many.count(True) == 4 and many.count(409) == 4


class Admin:
    id = None
    email = "admin@x.test"


async def make_admin(maker):
    async with maker() as s:
        u = User(email=f"{uuid.uuid4().hex}@admin.test", full_name="Admin", is_admin=True)
        s.add(u)
        await s.commit()
        return u


def test_sending_twice_and_send_versus_decline_have_one_winner():
    async def go(engine, maker):
        admin = await make_admin(maker)
        art, _, (b1, b2) = await seed(maker, buyers=2)
        q1 = await make_quote(maker, art, b1, status="requested")

        async def send():
            async with maker() as s:
                try:
                    await sq.send_quote(s, q1, admin, shipping="100", note="", seen_price="16000.10")
                    return "ok"
                except sq.QuoteError as exc:
                    return exc.status_code

        twice = await asyncio.gather(send(), send(), send())
        q2 = await make_quote(maker, art, b2, status="requested")

        async def decline():
            async with maker() as s:
                try:
                    await sq.decline(s, q2, admin, "no")
                    return "ok"
                except sq.QuoteError as exc:
                    return exc.status_code

        async def send2():
            async with maker() as s:
                try:
                    await sq.send_quote(s, q2, admin, shipping="100", note="", seen_price="16000.10")
                    return "ok"
                except sq.QuoteError as exc:
                    return exc.status_code

        versus = await asyncio.gather(decline(), send2())
        async with maker() as s:
            final = (await s.execute(select(ShippingQuote.status).where(ShippingQuote.id == q2))).scalar()
        return twice, versus, final

    twice, versus, final = run(go)
    assert twice.count("ok") == 1 and twice.count(409) == 2
    # send then decline both succeed (a sent quote can be withdrawn); decline then send cannot
    assert versus.count("ok") >= 1 and final in ("declined", "quoted")


def test_webhook_pay_and_sweep_race_keeps_the_money_and_the_quote_consistent():
    async def go(engine, maker):
        art, _, (buyer, other) = await seed(maker, buyers=2)
        quote = await make_quote(maker, art, buyer)
        waiting = await make_quote(maker, art, other, status="requested")
        provider = fresh_provider()
        _, order_id, rzp, _ = await pay_quote(maker, provider, buyer, quote)
        body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
            "id": f"pay_Q{uuid.uuid4().hex[:10]}", "order_id": rzp, "amount": 2050060, "currency": "INR",
            "status": "captured"}}}}).encode()

        run_id = uuid.uuid4().hex[:8]

        async def hook(i):
            async with maker() as s:
                return await razorpay_webhook.process_webhook(
                    s, raw_body=body, event_id_header=f"evt_q{run_id}_{i}")

        async def sweep():
            async with maker() as s:
                await quote_state.sweep(s)
                return await orders_service.expire_unpaid_orders(s)

        await asyncio.gather(hook(1), sweep(), hook(2), sweep())
        async with maker() as s:
            statuses = {k: (await s.execute(select(ShippingQuote.status).where(
                ShippingQuote.id == v))).scalar() for k, v in (("mine", quote), ("other", waiting))}
            art_row = (await s.execute(select(Artwork).where(Artwork.id == art))).scalar_one()
            pay = (await s.execute(select(Payment).where(Payment.order_id == uuid.UUID(order_id)))).scalar_one()
        return statuses, art_row, pay

    statuses, art_row, pay = run(go)
    assert statuses == {"mine": "paid", "other": "closed"}
    assert (art_row.status, art_row.sold_price) == (ArtworkStatus.sold, Decimal("16000.10"))
    assert pay.status == PaymentStatus.captured


def test_database_refuses_inconsistent_rows():
    async def go(engine, maker):
        art, profile, (b1,) = await seed(maker)
        async with maker() as s:  # two open quotes for one buyer and artwork
            for _ in range(2):
                s.add(ShippingQuote(buyer_id=b1, artwork_id=art, shipping_name="J",
                                    shipping_phone="+447700900123", shipping_address=ADDRESS, country="GB"))
            with pytest.raises(IntegrityError):
                await s.commit()
        async with maker() as s:  # quoted without amounts; an Indian "overseas" quote
            s.add(ShippingQuote(buyer_id=b1, artwork_id=art, status="quoted", shipping_name="J",
                                shipping_phone="+447700900123", shipping_address=ADDRESS, country="GB"))
            with pytest.raises(IntegrityError):
                await s.commit()
        async with maker() as s:
            s.add(ShippingQuote(buyer_id=b1, artwork_id=art, shipping_name="J",
                                shipping_phone="+447700900123", shipping_address=ADDRESS, country="IN"))
            with pytest.raises(IntegrityError):
                await s.commit()
        async with maker() as s:  # shipping may not swallow the whole total
            s.add(Order(order_number=f"X-{uuid.uuid4().hex[:6]}", buyer_id=b1, artwork_id=art,
                        artist_id=profile, source="direct", amount=Decimal("10"),
                        shipping_amount=Decimal("10")))
            with pytest.raises(IntegrityError):
                await s.commit()

    run(go)


def test_cancel_races_order_creation_with_one_consistent_outcome():
    async def go(engine, maker):
        results = []
        for _ in range(4):
            art, _, (buyer,) = await seed(maker)
            quote = await make_quote(maker, art, buyer)
            provider = fresh_provider()

            async def cancel():
                async with maker() as s:
                    try:
                        await sq.cancel_quote(s, user_id=buyer, quote_id=quote)
                        return "cancelled"
                    except sq.QuoteError as exc:
                        return exc.status_code

            res = await asyncio.gather(cancel(), pay_quote(maker, provider, buyer, quote))
            async with maker() as s:
                status = (await s.execute(select(ShippingQuote.status).where(ShippingQuote.id == quote))).scalar()
                orders = (await s.execute(select(Order).where(Order.artwork_id == art))).scalars().all()
                art_status = (await s.execute(select(Artwork.status).where(Artwork.id == art))).scalar()
            results.append((res, status, len(orders), art_status))
        return results

    for res, status, orders, art_status in run(go):
        if res[0] == "cancelled":  # cancel won: no order, nothing reserved
            assert status == "cancelled" and orders == 0 and art_status == ArtworkStatus.published
            assert res[1][0] == 409
        else:  # order won: cancel refused, quote untouched
            assert res[0] == 409 and res[1][0] == "ok"
            assert status == "quoted" and orders == 1 and art_status == ArtworkStatus.reserved


def test_new_status_is_allowed_and_junk_is_not():
    async def go(engine, maker):
        art, _, (b,) = await seed(maker)
        async with maker() as s:
            s.add(ShippingQuote(buyer_id=b, artwork_id=art, status="cancelled", shipping_name="J",
                                shipping_phone="+447700900123", shipping_address=ADDRESS, country="GB"))
            await s.commit()
        async with maker() as s:
            s.add(ShippingQuote(buyer_id=b, artwork_id=art, status="bogus", shipping_name="J",
                                shipping_phone="+447700900123", shipping_address=ADDRESS, country="GB"))
            with pytest.raises(IntegrityError):
                await s.commit()

    run(go)
