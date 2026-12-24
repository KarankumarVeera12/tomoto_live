"""Async dispatch worker driven by Celery or in-process asyncio queue."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Coroutine, TypeVar

from sqlalchemy import select

from app.database import async_session_factory
from app.models import DispatchOffer, OfferStatus, utc_now
from app.services.dispatch_service import (
    _as_utc,
    dispatch_order,
    enqueue_dispatch,
    get_local_dispatch_queue,
    sweep_expired_offers,
    sweep_unassigned_ready_orders,
)
from app.services.location_service import sweep_offline_riders
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)
T = TypeVar("T")

_worker_loop: asyncio.AbstractEventLoop | None = None
_worker_loop_lock = threading.Lock()


def _run_in_worker_loop(coro: Coroutine[Any, Any, T]) -> T:
    """Execute an async coroutine on a persistent worker event loop (safe for asyncpg/redis)."""
    global _worker_loop
    with _worker_loop_lock:
        if _worker_loop is None or _worker_loop.is_closed():
            _worker_loop = asyncio.new_event_loop()
            thread = threading.Thread(target=_worker_loop.run_forever, daemon=True)
            thread.start()
    future = asyncio.run_coroutine_threadsafe(coro, _worker_loop)
    return future.result()


async def _handle_dispatch_order(order_id: str) -> str | None:
    async with async_session_factory() as db:
        offer = await dispatch_order(db, order_id)
        return offer.id if offer else None


async def _handle_expire_offer(offer_id: str) -> bool:
    async with async_session_factory() as db:
        res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == offer_id))
        offer = res.scalar_one_or_none()
        if offer is None or offer.status != OfferStatus.PENDING.value:
            return False
        now = utc_now()
        if _as_utc(offer.expires_at) <= now:
            offer.status = OfferStatus.EXPIRED.value
            offer.responded_at = now
            await db.commit()
            await enqueue_dispatch(offer.order_id)
            return True
        return False


async def _handle_sweep_expired_offers() -> list[str]:
    async with async_session_factory() as db:
        expired_orders = await sweep_expired_offers(db)
        waiting_orders = await sweep_unassigned_ready_orders(db)
        return sorted(set(expired_orders + waiting_orders))


async def _handle_sweep_offline_riders() -> int:
    async with async_session_factory() as db:
        return await sweep_offline_riders(db)


@celery_app.task(name="app.workers.dispatch_worker.dispatch_order_task", bind=True, max_retries=3)
def dispatch_order_task(self, order_id: str) -> str | None:
    """Celery task: asynchronously match a READY order to the nearest available rider."""
    try:
        return _run_in_worker_loop(_handle_dispatch_order(order_id))
    except Exception as exc:
        logger.exception("Dispatch task failed for order %s", order_id)
        raise self.retry(exc=exc, countdown=2)


@celery_app.task(name="app.workers.dispatch_worker.expire_offer_task")
def expire_offer_task(offer_id: str) -> bool:
    """Celery task: expire an unanswered offer after 30s and re-dispatch to next rider."""
    return _run_in_worker_loop(_handle_expire_offer(offer_id))


@celery_app.task(name="app.workers.dispatch_worker.sweep_expired_offers_task")
def sweep_expired_offers_task() -> list[str]:
    """Celery beat task: sweep expired dispatch offers and trigger next-rider dispatch."""
    return _run_in_worker_loop(_handle_sweep_expired_offers())


@celery_app.task(name="app.workers.dispatch_worker.sweep_offline_riders_task")
def sweep_offline_riders_task() -> int:
    """Celery beat task: mark riders silent for >60s offline."""
    return _run_in_worker_loop(_handle_sweep_offline_riders())


async def _local_queue_consumer() -> None:
    """Consume order_ids from the local async dispatch queue."""
    queue = get_local_dispatch_queue()
    while True:
        order_id = await queue.get()
        try:
            await _handle_dispatch_order(order_id)
        except Exception:
            logger.exception("Local dispatch worker failed for order %s", order_id)
        finally:
            queue.task_done()


async def _local_periodic_sweeper() -> None:
    """Periodically expire timed-out offers (1s) and offline riders (5s) in local mode."""
    tick = 0
    while True:
        await asyncio.sleep(0.5)
        tick += 1
        try:
            await _handle_sweep_expired_offers()
            if tick % 10 == 0:
                await _handle_sweep_offline_riders()
        except Exception:
            logger.exception("Local periodic sweeper encountered an error")


async def run_local_worker_loop() -> None:
    """Run both the async dispatch queue consumer and periodic offer/rider sweepers."""
    await asyncio.gather(
        _local_queue_consumer(),
        _local_periodic_sweeper(),
    )
