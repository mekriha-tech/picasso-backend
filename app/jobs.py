"""In-process scheduler (PRD 4.9). One job so far: `expire_unpaid_orders` every 5 minutes.

Why this is safe on several instances: the job itself is idempotent and takes the artwork and
order row locks, so two instances running it at once cannot double-expire or corrupt anything.
The Postgres advisory lock on top only stops them doing the same scan twice. If this worker is
down, expiry still happens lazily when an artwork or order is read or purchased
(services/orders.py), so it is an optimisation of freshness, not of correctness.

The job body is `orders.expire_unpaid_orders`, called directly in tests; this module only
schedules it.
"""
import asyncio
import logging
from contextlib import suppress

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.services import orders as orders_service
from app.services import quote_state

log = logging.getLogger("app.jobs")

EXPIRE_UNPAID_ORDERS_INTERVAL_SECONDS = 5 * 60
FIRST_RUN_DELAY_SECONDS = 15
ADVISORY_LOCK_KEY = 7_201_001  # arbitrary, unique to this job


async def run_expire_unpaid_orders(engine: AsyncEngine, session_factory: async_sessionmaker) -> int | None:
    """One cycle under an advisory lock. Returns the number of orders expired, or None if another
    instance holds the lock. The lock is transaction-scoped on a dedicated connection, so it is
    released when that connection's transaction ends, even if we crash."""
    async with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            got = (
                await conn.execute(
                    text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_KEY}
                )
            ).scalar()
            if not got:
                await conn.rollback()
                return None
        try:
            async with session_factory() as db:
                expired = await orders_service.expire_unpaid_orders(db)
                # Expire old shipping quotes and close those whose artwork was withdrawn.
                await quote_state.sweep(db)
                return expired
        finally:
            await conn.rollback()


async def scheduler_loop(engine: AsyncEngine, session_factory: async_sessionmaker) -> None:
    await asyncio.sleep(FIRST_RUN_DELAY_SECONDS)
    while True:
        try:
            count = await run_expire_unpaid_orders(engine, session_factory)
            if count:
                log.info("expire_unpaid_orders: released %d order(s)", count)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("expire_unpaid_orders failed; will retry next cycle")
        await asyncio.sleep(EXPIRE_UNPAID_ORDERS_INTERVAL_SECONDS)


def start_scheduler(engine: AsyncEngine, session_factory: async_sessionmaker) -> asyncio.Task:
    return asyncio.create_task(scheduler_loop(engine, session_factory), name="expire-unpaid-orders")


async def stop_scheduler(task: asyncio.Task) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
