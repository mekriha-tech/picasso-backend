"""The parts of checkout that only a real Postgres can prove: row locks, the partial unique index
under a genuine race, the advisory lock, concurrent webhook replay.

Skipped unless ORDERS_TEST_POSTGRES_URL points at a THROWAWAY database already migrated to head
(`alembic upgrade head`), e.g. postgresql+asyncpg://postgres@127.0.0.1:5432/picasso_test.
Never point it at a real database: it inserts users, artworks and orders.
"""
import asyncio
import json
import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import jobs
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.notification import Notification
from app.models.order import Order, OrderSource, OrderStatus, Payment, PaymentEvent, PaymentStatus
from app.models.user import ArtistStatus, User
from app.services import orders as orders_service
from app.services import razorpay_webhook
from app.services.orders import OrderError, ShippingDetails
from tests.fakes import FakePaymentProvider


def fresh_provider():
    # the database is shared between tests, and provider order ids are unique there
    return FakePaymentProvider(prefix=f"order_PG{uuid.uuid4().hex[:10]}")

URL = os.environ.get("ORDERS_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="ORDERS_TEST_POSTGRES_URL not set")

DETAILS = ShippingDetails("Asha Rao", "+919876543210", {
    "line1": "1 Road", "city": "Pune", "state": "MH", "pincode": "411001", "country": "IN"})


def run(coro_fn):
    async def main():
        engine = create_async_engine(URL, poolclass=NullPool)
        maker = async_sessionmaker(engine, autoflush=False, expire_on_commit=False, class_=AsyncSession)
        try:
            return await coro_fn(engine, maker)
        finally:
            await engine.dispose()

    return asyncio.run(main())


async def seed(maker, buyers=1, price="16000.10"):
    async with maker() as s:
        artist_user = User(email=f"{uuid.uuid4().hex}@a.test", full_name="Artist", artist_status=ArtistStatus.approved)
        s.add(artist_user)
        await s.flush()
        profile = ArtistProfile(user_id=artist_user.id, display_name="Artist",
                                slug=f"a-{uuid.uuid4().hex[:8]}", primary_medium="Oil")
        s.add(profile)
        await s.flush()
        art = Artwork(artist_id=profile.id, title="T", slug=f"w-{uuid.uuid4().hex[:8]}", year=2024,
                      medium="Oil", status=ArtworkStatus.published, listing_type=ListingType.sale,
                      price=Decimal(price))
        s.add(art)
        users = [User(email=f"{uuid.uuid4().hex}@b.test", full_name=f"Buyer {i}") for i in range(buyers)]
        s.add_all(users)
        await s.commit()
        return art.id, profile.id, [u.id for u in users]


async def buy(maker, provider, artwork_id, user_id):
    async with maker() as s:
        user = (await s.execute(select(User).where(User.id == user_id))).scalar_one()
        try:
            result, checkout = await orders_service.purchase_artwork(
                s, user=user, artwork_id=artwork_id, details=DETAILS, provider=provider)
            return "ok", str(result.order.id), checkout.order_id
        except OrderError as exc:
            return exc.status_code, exc.detail, None


def test_many_buyers_race_for_one_artwork():
    async def go(engine, maker):
        art, _, buyers = await seed(maker, buyers=12)
        provider = fresh_provider()
        results = await asyncio.gather(*[buy(maker, provider, art, b) for b in buyers])
        winners = [r for r in results if r[0] == "ok"]
        losers = [r for r in results if r[0] != "ok"]
        async with maker() as s:
            live = (await s.execute(select(func.count()).select_from(Order).where(
                Order.artwork_id == art, Order.status == OrderStatus.pending_payment))).scalar()
            status = (await s.execute(select(Artwork.status).where(Artwork.id == art))).scalar()
        return winners, losers, live, status, len(provider.orders)

    winners, losers, live, status, provider_orders = run(go)
    assert len(winners) == 1 and len(losers) == 11
    assert {r[:2] for r in losers} == {(409, "This artwork is no longer available")}
    assert live == 1 and status == ArtworkStatus.reserved
    assert provider_orders == 1  # only the winner ever reached Razorpay


def test_one_buyer_double_submitting_gets_one_order_and_one_razorpay_order():
    async def go(engine, maker):
        art, _, (buyer,) = await seed(maker)
        provider = fresh_provider()
        results = await asyncio.gather(*[buy(maker, provider, art, buyer) for _ in range(6)])
        async with maker() as s:
            orders = (await s.execute(select(func.count()).select_from(Order).where(Order.artwork_id == art))).scalar()
            ref = (await s.execute(select(Payment.provider_ref).join(Order).where(Order.artwork_id == art))).scalar()
        return results, orders, ref

    results, orders, ref = run(go)
    assert all(r[0] == "ok" for r in results), results
    assert orders == 1 and {r[1] for r in results} == {results[0][1]}
    assert {r[2] for r in results} == {ref}  # every caller was told the stored Razorpay order id


def test_unique_index_refuses_a_second_live_order_even_without_the_lock():
    async def go(engine, maker):
        art, profile, (b1, b2) = await seed(maker, buyers=2)
        async with maker() as s:
            for n, buyer in enumerate((b1, b2)):
                s.add(Order(order_number=f"IDX-{uuid.uuid4().hex[:6]}", buyer_id=buyer, artwork_id=art,
                            artist_id=profile, source=OrderSource.direct, amount=Decimal("5")))
                if n == 0:
                    await s.commit()
            with pytest.raises(IntegrityError):
                await s.commit()

    run(go)


def captured_body(rzp_order, amount=1600010):
    return json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": "pay_PG1", "order_id": rzp_order, "amount": amount, "currency": "INR", "status": "captured"}}}}).encode()


def test_concurrent_webhook_replays_apply_once():
    async def go(engine, maker):
        art, _, (buyer,) = await seed(maker)
        provider = fresh_provider()
        _, order_id, rzp = await buy(maker, provider, art, buyer)

        async def deliver():
            async with maker() as s:
                return await razorpay_webhook.process_webhook(
                    s, raw_body=captured_body(rzp), event_id_header="evt_same")

        results = await asyncio.gather(*[deliver() for _ in range(6)])
        async with maker() as s:
            events = (await s.execute(select(func.count()).select_from(PaymentEvent).where(
                PaymentEvent.event_id == "evt_same"))).scalar()
            order = (await s.execute(select(Order).where(Order.id == uuid.UUID(order_id)))).scalar_one()
            artwork = (await s.execute(select(Artwork).where(Artwork.id == art))).scalar_one()
            told = (await s.execute(
                select(Notification.kind).where(Notification.link_url.in_(
                    [f"/orders/{order_id}", "/studio/orders"]))
                .where(Notification.dedupe_key.like(f"order:{order_id}:%"))
            )).scalars().all()
        return results, events, order, artwork, told

    results, events, order, artwork, told = run(go)
    assert sorted(told) == ["artwork_sold", "order_paid"]
    assert sum(r.outcome == "paid" for r in results) == 1
    assert all(r.status in ("processed", "duplicate") for r in results)
    assert events == 1 and order.status == OrderStatus.paid
    assert (artwork.status, artwork.sold_price) == (ArtworkStatus.sold, Decimal("16000.10"))


def test_webhook_and_pay_race_and_expiry_race_leave_one_consistent_state():
    async def go(engine, maker):
        art, _, (buyer,) = await seed(maker)
        provider = fresh_provider()
        _, order_id, rzp = await buy(maker, provider, art, buyer)
        async with maker() as s:  # past its window
            await s.execute(text("UPDATE orders SET payment_due_at = now() - interval '1 minute' WHERE id = :i"),
                            {"i": order_id})
            await s.commit()

        async def webhook(i):
            async with maker() as s:
                return await razorpay_webhook.process_webhook(
                    s, raw_body=captured_body(rzp), event_id_header=f"evt_{i}")

        async def expire():
            async with maker() as s:
                return await orders_service.expire_unpaid_orders(s)

        await asyncio.gather(webhook(1), expire(), webhook(2), expire())
        async with maker() as s:
            order = (await s.execute(select(Order).where(Order.id == uuid.UUID(order_id)))).scalar_one()
            artwork = (await s.execute(select(Artwork).where(Artwork.id == art))).scalar_one()
            payment = (await s.execute(select(Payment).where(Payment.order_id == order.id))).scalar_one()
        return order, artwork, payment

    order, artwork, payment = run(go)
    # whichever won the lock, the money is accounted for and the work is not left reserved
    assert payment.status == PaymentStatus.captured
    assert order.status == OrderStatus.paid and artwork.status == ArtworkStatus.sold


def test_advisory_lock_keeps_a_second_instance_out():
    async def go(engine, maker):
        async with engine.connect() as holder:
            await holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": jobs.ADVISORY_LOCK_KEY})
            blocked = await jobs.run_expire_unpaid_orders(engine, maker)
            await holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": jobs.ADVISORY_LOCK_KEY})
            await holder.commit()
        free = await jobs.run_expire_unpaid_orders(engine, maker)
        return blocked, free

    blocked, free = run(go)
    assert blocked is None and isinstance(free, int)


def test_purchase_failure_releases_on_postgres():
    from app.services.payment_provider import ProviderUnavailableError

    async def go(engine, maker):
        art, _, (b1, b2) = await seed(maker, buyers=2)
        provider = fresh_provider()
        provider.create_error = ProviderUnavailableError("timeout")
        first = await buy(maker, provider, art, b1)
        provider.create_error = None
        second = await buy(maker, provider, art, b2)
        return first, second

    first, second = run(go)
    assert first[0] == 503 and second[0] == "ok"
