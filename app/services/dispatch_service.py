"""Async dispatch queue, nearest-rider offer generation, 30s expiry, and race-safe assignment."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory, get_redis, get_settings
from app.models import DispatchOffer, OfferStatus, Order, OrderStatus, Rider, utc_now
from app.security import ConflictError, ForbiddenError, NotFoundError
from app.services.location_service import (
    estimate_eta_seconds,
    find_nearest_available_riders,
    get_rider_live_location,
    tracking_broker,
)

# Per-order in-process locks to serialize dispatch and assignment cleanly under concurrency
_order_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_sqlite_write_lock = asyncio.Lock()

# Async queue for in-process background dispatch worker (never runs inside HTTP request)
_local_dispatch_queue: asyncio.Queue[str] | None = None
_local_worker_task: asyncio.Task | None = None


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_local_dispatch_queue() -> asyncio.Queue[str]:
    global _local_dispatch_queue
    if _local_dispatch_queue is None:
        _local_dispatch_queue = asyncio.Queue()
    return _local_dispatch_queue


async def ensure_local_worker_running() -> None:
    """Start the in-process async dispatch & expiry worker if DISPATCH_BACKEND=local."""
    global _local_worker_task
    settings = get_settings()
    if settings.DISPATCH_BACKEND == "celery":
        return
    if _local_worker_task is None or _local_worker_task.done():
        from app.workers.dispatch_worker import run_local_worker_loop

        _local_worker_task = asyncio.create_task(run_local_worker_loop())


async def stop_local_worker() -> None:
    """Gracefully stop the in-process dispatch worker on shutdown."""
    global _local_worker_task, _local_dispatch_queue
    if _local_worker_task is not None and not _local_worker_task.done():
        _local_worker_task.cancel()
        try:
            await _local_worker_task
        except asyncio.CancelledError:
            pass
    _local_worker_task = None
    _local_dispatch_queue = None


async def enqueue_dispatch(order_id: str) -> None:
    """Push order_id onto the async dispatch queue (never executes dispatch inside HTTP request)."""
    settings = get_settings()
    if settings.DISPATCH_BACKEND == "celery":
        from app.workers.dispatch_worker import dispatch_order_task

        dispatch_order_task.delay(order_id)
        return

    await ensure_local_worker_running()
    await get_local_dispatch_queue().put(order_id)


async def expire_stale_offers_for_order(db: AsyncSession, order_id: str) -> int:
    """Expire any PENDING offers for order_id whose expires_at has passed."""
    now = utc_now()
    res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
    )
    offers = list(res.scalars().all())
    expired_count = 0
    for offer in offers:
        if _as_utc(offer.expires_at) <= now:
            offer.status = OfferStatus.EXPIRED.value
            offer.responded_at = now
            expired_count += 1
    if expired_count:
        await db.commit()
    return expired_count


async def dispatch_order(db: AsyncSession, order_id: str) -> DispatchOffer | None:
    """Offer a READY, unassigned order to the nearest available rider within radius."""
    settings = get_settings()
    lock = _order_locks[order_id]

    async with lock:
        redis = await get_redis()
        dist_lock_key = f"lock:dispatch:{order_id}"
        acquired_dist_lock = False
        if not settings.USE_FAKE_REDIS:
            acquired_dist_lock = bool(await redis.set(dist_lock_key, "1", nx=True, ex=10))
            if not acquired_dist_lock:
                return None

        try:
            res = await db.execute(select(Order).where(Order.id == order_id))
            order = res.scalar_one_or_none()
            if order is None or order.status != OrderStatus.READY.value or order.rider_id is not None:
                return None

            await expire_stale_offers_for_order(db, order_id)

            existing_res = await db.execute(
                select(DispatchOffer).where(
                    DispatchOffer.order_id == order_id,
                    DispatchOffer.status == OfferStatus.PENDING.value,
                )
            )
            existing_pending = existing_res.scalar_one_or_none()
            if existing_pending is not None:
                return existing_pending

            prev_res = await db.execute(
                select(DispatchOffer).where(DispatchOffer.order_id == order_id)
            )
            prev_offers = list(prev_res.scalars().all())
            attempted_riders = {
                o.rider_id
                for o in prev_offers
                if o.status in (OfferStatus.EXPIRED.value, OfferStatus.REJECTED.value, OfferStatus.PENDING.value)
            }

            candidates = await find_nearest_available_riders(
                db,
                lat=order.pickup_lat,
                lng=order.pickup_lng,
                radius_km=settings.DISPATCH_RADIUS_KM,
                excluded_rider_ids=attempted_riders,
            )
            if not candidates and settings.DISPATCH_MAX_RADIUS_KM > settings.DISPATCH_RADIUS_KM:
                candidates = await find_nearest_available_riders(
                    db,
                    lat=order.pickup_lat,
                    lng=order.pickup_lng,
                    radius_km=settings.DISPATCH_MAX_RADIUS_KM,
                    excluded_rider_ids=attempted_riders,
                )

            if not candidates:
                return None

            chosen_rider, dist_km = candidates[0]
            now = utc_now()
            offer = DispatchOffer(
                order_id=order.id,
                rider_id=chosen_rider.id,
                status=OfferStatus.PENDING.value,
                distance_km=dist_km,
                attempt_number=len(prev_offers) + 1,
                created_at=now,
                expires_at=now + timedelta(seconds=settings.OFFER_TIMEOUT_SECONDS),
            )
            db.add(offer)
            await db.commit()
            await db.refresh(offer)

            if settings.DISPATCH_BACKEND == "celery":
                from app.workers.dispatch_worker import expire_offer_task

                expire_offer_task.apply_async((offer.id,), countdown=settings.OFFER_TIMEOUT_SECONDS)

            return offer
        finally:
            if acquired_dist_lock:
                try:
                    await redis.delete(dist_lock_key)
                except Exception:
                    pass


async def sweep_unassigned_ready_orders(db: AsyncSession) -> list[str]:
    """Re-enqueue READY orders with no assigned rider and no active PENDING offer."""
    ready_res = await db.execute(
        select(Order.id).where(
            Order.status == OrderStatus.READY.value,
            Order.rider_id.is_(None),
        )
    )
    ready_ids = list(ready_res.scalars().all())
    if not ready_ids:
        return []

    pending_res = await db.execute(
        select(DispatchOffer.order_id).where(
            DispatchOffer.order_id.in_(ready_ids),
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
    )
    pending_order_ids = set(pending_res.scalars().all())
    to_dispatch = [oid for oid in ready_ids if oid not in pending_order_ids]
    for oid in to_dispatch:
        await enqueue_dispatch(oid)
    return to_dispatch


async def reject_offer(
    db: AsyncSession,
    rider_id: str,
    offer_id: str,
) -> DispatchOffer:
    """Explicitly reject a pending offer and immediately dispatch to the next rider."""
    offer_res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == offer_id))
    offer = offer_res.scalar_one_or_none()
    if offer is None:
        raise NotFoundError(f"Offer '{offer_id}' not found", code="OFFER_NOT_FOUND")
    if offer.rider_id != rider_id:
        raise ForbiddenError("Offer does not belong to this rider", code="OFFER_FORBIDDEN")
    if offer.status != OfferStatus.PENDING.value:
        raise ConflictError(
            f"Offer is in status '{offer.status}' and cannot be rejected",
            code="OFFER_NOT_PENDING",
        )

    offer.status = OfferStatus.REJECTED.value
    offer.responded_at = utc_now()
    await db.commit()
    await db.refresh(offer)
    await enqueue_dispatch(offer.order_id)
    return offer


async def sweep_expired_offers(db: AsyncSession) -> list[str]:
    """Expire all timed-out PENDING offers and enqueue their orders for the next rider."""
    now = utc_now()
    res = await db.execute(
        select(DispatchOffer).where(DispatchOffer.status == OfferStatus.PENDING.value)
    )
    pending_offers = list(res.scalars().all())
    orders_to_redispatch: set[str] = set()

    for offer in pending_offers:
        if _as_utc(offer.expires_at) <= now:
            offer.status = OfferStatus.EXPIRED.value
            offer.responded_at = now
            orders_to_redispatch.add(offer.order_id)

    if orders_to_redispatch:
        await db.commit()
        for oid in orders_to_redispatch:
            await enqueue_dispatch(oid)

    return sorted(orders_to_redispatch)


async def get_rider_offers(db: AsyncSession, rider_id: str) -> list[DispatchOffer]:
    """Return active unexpired PENDING offers for the specified rider."""
    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id))
    if rider_res.scalar_one_or_none() is None:
        raise NotFoundError(f"Rider '{rider_id}' not found", code="RIDER_NOT_FOUND")

    now = utc_now()
    res = await db.execute(
        select(DispatchOffer)
        .where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
        .order_by(DispatchOffer.created_at.asc())
    )
    offers = list(res.scalars().all())
    active_offers: list[DispatchOffer] = []
    expired_order_ids: list[str] = []

    for offer in offers:
        if _as_utc(offer.expires_at) <= now:
            offer.status = OfferStatus.EXPIRED.value
            offer.responded_at = now
            expired_order_ids.append(offer.order_id)
        else:
            active_offers.append(offer)

    if expired_order_ids:
        await db.commit()
        for oid in expired_order_ids:
            await enqueue_dispatch(oid)

    return active_offers


async def accept_offer(
    db: AsyncSession,
    rider_id: str,
    offer_id: str,
) -> tuple[DispatchOffer, Order]:
    """Atomically accept a dispatch offer, guaranteeing 1 rider/order and <= rider capacity."""
    offer_res = await db.execute(select(DispatchOffer).where(DispatchOffer.id == offer_id))
    offer = offer_res.scalar_one_or_none()
    if offer is None:
        raise NotFoundError(f"Offer '{offer_id}' not found", code="OFFER_NOT_FOUND")
    if offer.rider_id != rider_id:
        raise ForbiddenError("Offer does not belong to this rider", code="OFFER_FORBIDDEN")

    now = utc_now()
    if offer.status != OfferStatus.PENDING.value:
        raise ConflictError(
            f"Offer is in status '{offer.status}' and cannot be accepted",
            code="OFFER_NOT_PENDING",
        )

    if _as_utc(offer.expires_at) <= now:
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        await db.commit()
        await enqueue_dispatch(offer.order_id)
        raise ConflictError("Offer has expired", code="OFFER_EXPIRED")

    order_id = offer.order_id
    lock = _order_locks[order_id]

    async with lock:
        async with _sqlite_write_lock:
            # 1. Atomically claim the order ONLY if rider_id IS NULL and status == READY
            res_order = await db.execute(
                update(Order)
                .where(
                    Order.id == order_id,
                    Order.rider_id.is_(None),
                    Order.status == OrderStatus.READY.value,
                )
                .values(rider_id=rider_id, updated_at=now)
            )
            if res_order.rowcount != 1:
                await db.rollback()
                await db.execute(
                    update(DispatchOffer)
                    .where(
                        DispatchOffer.id == offer_id,
                        DispatchOffer.status == OfferStatus.PENDING.value,
                    )
                    .values(status=OfferStatus.CANCELLED.value, responded_at=now)
                )
                await db.commit()
                raise ConflictError(
                    "Order is already assigned or no longer ready for pickup",
                    code="ORDER_ALREADY_ASSIGNED",
                )

            # 2. Atomically increment rider active_orders_count ONLY if below capacity
            res_rider = await db.execute(
                update(Rider)
                .where(
                    Rider.id == rider_id,
                    Rider.active_orders_count < Rider.capacity,
                )
                .values(active_orders_count=Rider.active_orders_count + 1)
            )
            if res_rider.rowcount != 1:
                await db.rollback()
                await db.execute(
                    update(DispatchOffer)
                    .where(
                        DispatchOffer.id == offer_id,
                        DispatchOffer.status == OfferStatus.PENDING.value,
                    )
                    .values(status=OfferStatus.CANCELLED.value, responded_at=now)
                )
                await db.commit()
                # Re-dispatch order immediately so another eligible rider can pick it up
                await enqueue_dispatch(order_id)
                raise ConflictError(
                    "Rider has reached maximum concurrent order capacity",
                    code="RIDER_CAPACITY_EXCEEDED",
                )

            # 3. Atomically mark offer ACCEPTED
            res_offer = await db.execute(
                update(DispatchOffer)
                .where(
                    DispatchOffer.id == offer_id,
                    DispatchOffer.status == OfferStatus.PENDING.value,
                )
                .values(status=OfferStatus.ACCEPTED.value, responded_at=now)
            )
            if res_offer.rowcount != 1:
                await db.rollback()
                raise ConflictError("Offer was already processed", code="OFFER_ALREADY_PROCESSED")

            # 4. Cancel any other pending offers for the same order
            await db.execute(
                update(DispatchOffer)
                .where(
                    DispatchOffer.order_id == order_id,
                    DispatchOffer.id != offer_id,
                    DispatchOffer.status == OfferStatus.PENDING.value,
                )
                .values(status=OfferStatus.CANCELLED.value, responded_at=now)
            )

            # 5. Compute initial live ETA
            order_q = await db.execute(select(Order).where(Order.id == order_id))
            order = order_q.scalar_one()
            live_loc = await get_rider_live_location(db, rider_id)
            rider_lat = live_loc["lat"] if live_loc else None
            rider_lng = live_loc["lng"] if live_loc else None
            speed_mps = live_loc.get("speed_mps") if live_loc else None

            eta = estimate_eta_seconds(
                rider_lat=rider_lat,
                rider_lng=rider_lng,
                pickup_lat=order.pickup_lat,
                pickup_lng=order.pickup_lng,
                delivery_lat=order.delivery_lat,
                delivery_lng=order.delivery_lng,
                order_status=order.status,
                speed_mps=speed_mps,
            )
            order.eta_seconds = eta
            await db.commit()
            await db.refresh(order)
            await db.refresh(offer)

    await tracking_broker.publish(
        order.id,
        {
            "event": "rider_assigned",
            "order_id": order.id,
            "status": order.status,
            "rider_id": rider_id,
            "rider_location": (
                {"lat": rider_lat, "lng": rider_lng}
                if rider_lat is not None and rider_lng is not None
                else None
            ),
            "eta_seconds": eta,
            "updated_at": now.isoformat(),
        },
    )
    return offer, order
