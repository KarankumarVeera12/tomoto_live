"""Rider location ingestion (Redis GEO + 60s offline TTL), ETA computation, and live tracking pub/sub."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_redis, get_settings
from app.models import Order, OrderStatus, Rider, utc_now
from app.security import NotFoundError

RIDERS_GEO_KEY = "riders:geo"
RIDERS_LAST_SEEN_KEY = "riders:last_seen"
RIDER_ALIVE_PREFIX = "riders:alive:"
TRACK_CHANNEL_PREFIX = "order:track:"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 coordinates."""
    r_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lambda / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return r_km * c


def estimate_eta_seconds(
    rider_lat: float | None,
    rider_lng: float | None,
    pickup_lat: float,
    pickup_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    order_status: str,
    speed_mps: float | None = None,
) -> int:
    """Estimate remaining delivery time in seconds based on order status and live rider location."""
    if order_status == OrderStatus.DELIVERED.value:
        return 0
    if order_status == OrderStatus.CANCELLED.value:
        return 0

    settings = get_settings()
    effective_speed = settings.AVERAGE_RIDER_SPEED_MPS
    if speed_mps is not None and speed_mps > 1.0:
        effective_speed = max(3.0, min(15.0, float(speed_mps)))
    multiplier = settings.ROAD_DISTANCE_MULTIPLIER

    if rider_lat is None or rider_lng is None:
        dist_km = haversine_km(pickup_lat, pickup_lng, delivery_lat, delivery_lng) * multiplier
        base_prep = 300 if order_status in (OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value) else 60
        return max(30, int((dist_km * 1000.0) / effective_speed) + base_prep)

    if order_status == OrderStatus.PICKED_UP.value:
        dist_km = haversine_km(rider_lat, rider_lng, delivery_lat, delivery_lng) * multiplier
        return max(15, int((dist_km * 1000.0) / effective_speed))

    to_pickup_km = haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng) * multiplier
    to_drop_km = haversine_km(pickup_lat, pickup_lng, delivery_lat, delivery_lng) * multiplier
    pickup_dwell = 60
    return max(30, int(((to_pickup_km + to_drop_km) * 1000.0) / effective_speed) + pickup_dwell)


class TrackingBroker:
    """In-process + Redis pub/sub fan-out for live order tracking streams."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    def subscribe_local(self, order_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers[order_id].add(queue)
        return queue

    def unsubscribe_local(self, order_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(order_id)
        if subs:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(order_id, None)

    async def publish(self, order_id: str, payload: dict[str, Any]) -> None:
        event = dict(payload)
        event.setdefault("order_id", order_id)
        event.setdefault("timestamp", utc_now().isoformat())

        for queue in list(self._subscribers.get(order_id, ())):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

        settings = get_settings()
        if not settings.USE_FAKE_REDIS:
            try:
                redis = await get_redis()
                await redis.publish(f"{TRACK_CHANNEL_PREFIX}{order_id}", json.dumps(event))
            except Exception:
                pass


tracking_broker = TrackingBroker()


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def seed_rider_location(
    rider_id: str,
    lat: float,
    lng: float,
    speed_mps: float | None = None,
    heading: float | None = None,
) -> None:
    """Write a rider's coordinates to Redis GEO and set the 60s alive TTL."""
    settings = get_settings()
    redis = await get_redis()
    now_ts = time.time()
    meta = json.dumps(
        {
            "lat": lat,
            "lng": lng,
            "speed_mps": speed_mps,
            "heading": heading,
            "last_seen": now_ts,
        }
    )
    try:
        await redis.geoadd(RIDERS_GEO_KEY, (lng, lat, rider_id))
    except Exception:
        pass
    await redis.set(f"{RIDER_ALIVE_PREFIX}{rider_id}", meta, ex=settings.RIDER_OFFLINE_SECONDS)
    await redis.zadd(RIDERS_LAST_SEEN_KEY, {rider_id: now_ts})


async def update_rider_location(
    db: AsyncSession,
    rider_id: str,
    lat: float,
    lng: float,
    speed_mps: float | None = None,
    heading: float | None = None,
) -> Rider:
    """Ingest a rider location ping, update Redis GEO + DB, and broadcast updated ETAs."""
    result = await db.execute(select(Rider).where(Rider.id == rider_id))
    rider = result.scalar_one_or_none()
    if rider is None:
        raise NotFoundError(f"Rider '{rider_id}' not found", code="RIDER_NOT_FOUND")

    now = utc_now()
    await seed_rider_location(rider_id, lat, lng, speed_mps=speed_mps, heading=heading)

    rider.is_online = True
    rider.last_lat = lat
    rider.last_lng = lng
    rider.last_speed_mps = speed_mps
    rider.last_seen_at = now

    active_res = await db.execute(
        select(Order).where(
            Order.rider_id == rider_id,
            Order.status.in_(
                [
                    OrderStatus.ACCEPTED.value,
                    OrderStatus.READY.value,
                    OrderStatus.PICKED_UP.value,
                ]
            ),
        )
    )
    active_orders = list(active_res.scalars().all())
    tracking_events: list[tuple[str, dict[str, Any]]] = []

    for order in active_orders:
        new_eta = estimate_eta_seconds(
            rider_lat=lat,
            rider_lng=lng,
            pickup_lat=order.pickup_lat,
            pickup_lng=order.pickup_lng,
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            order_status=order.status,
            speed_mps=speed_mps,
        )
        order.eta_seconds = new_eta
        order.updated_at = now
        tracking_events.append(
            (
                order.id,
                {
                    "event": "rider_location",
                    "order_id": order.id,
                    "status": order.status,
                    "rider_id": rider_id,
                    "rider_location": {"lat": lat, "lng": lng},
                    "eta_seconds": new_eta,
                    "updated_at": now.isoformat(),
                },
            )
        )

    await db.commit()
    await db.refresh(rider)

    for order_id, event_payload in tracking_events:
        await tracking_broker.publish(order_id, event_payload)

    return rider


async def get_rider_live_location(db: AsyncSession, rider_id: str) -> dict[str, Any] | None:
    """Return live rider location if rider is online (seen within RIDER_OFFLINE_SECONDS)."""
    settings = get_settings()
    redis = await get_redis()
    raw = await redis.get(f"{RIDER_ALIVE_PREFIX}{rider_id}")
    if raw:
        data = json.loads(raw)
        if time.time() - float(data.get("last_seen", 0)) <= settings.RIDER_OFFLINE_SECONDS:
            return {
                "lat": float(data["lat"]),
                "lng": float(data["lng"]),
                "speed_mps": data.get("speed_mps"),
                "heading": data.get("heading"),
                "last_seen": float(data["last_seen"]),
                "is_online": True,
            }

    res = await db.execute(select(Rider).where(Rider.id == rider_id))
    rider = res.scalar_one_or_none()
    if rider is None or rider.last_lat is None or rider.last_lng is None or rider.last_seen_at is None:
        return None

    last_seen = _as_utc(rider.last_seen_at)
    if last_seen is None:
        return None
    age = (utc_now() - last_seen).total_seconds()
    if age > settings.RIDER_OFFLINE_SECONDS:
        return None
    return {
        "lat": rider.last_lat,
        "lng": rider.last_lng,
        "speed_mps": rider.last_speed_mps,
        "heading": None,
        "last_seen": last_seen.timestamp(),
        "is_online": True,
    }


async def sweep_offline_riders(db: AsyncSession) -> int:
    """Mark riders silent for more than RIDER_OFFLINE_SECONDS as offline and prune from Redis GEO."""
    settings = get_settings()
    redis = await get_redis()
    cutoff_ts = time.time() - settings.RIDER_OFFLINE_SECONDS
    cutoff_dt = utc_now() - timedelta(seconds=settings.RIDER_OFFLINE_SECONDS)

    stale_ids = await redis.zrangebyscore(RIDERS_LAST_SEEN_KEY, "-inf", cutoff_ts)
    if stale_ids:
        await redis.zrem(RIDERS_GEO_KEY, *stale_ids)
        await redis.zrem(RIDERS_LAST_SEEN_KEY, *stale_ids)
        for rid in stale_ids:
            await redis.delete(f"{RIDER_ALIVE_PREFIX}{rid}")

    res = await db.execute(
        update(Rider)
        .where(
            Rider.is_online.is_(True),
            (Rider.last_seen_at.is_(None)) | (Rider.last_seen_at < cutoff_dt),
        )
        .values(is_online=False)
    )
    if res.rowcount and res.rowcount > 0:
        await db.commit()
    return int(res.rowcount or 0)


async def find_nearest_available_riders(
    db: AsyncSession,
    lat: float,
    lng: float,
    radius_km: float,
    excluded_rider_ids: set[str] | None = None,
) -> list[tuple[Rider, float]]:
    """Query Redis GEO (with DB fallback) for nearest online riders within radius_km with free capacity."""
    await sweep_offline_riders(db)

    settings = get_settings()
    excluded = excluded_rider_ids or set()
    redis = await get_redis()

    geo_distances: dict[str, float] = {}
    try:
        geo_results = await redis.geosearch(
            RIDERS_GEO_KEY,
            longitude=lng,
            latitude=lat,
            radius=radius_km,
            unit="km",
            withdist=True,
            sort="ASC",
        )
        for item in geo_results:
            member_id = item[0] if isinstance(item, (list, tuple)) else item
            dist = float(item[1]) if isinstance(item, (list, tuple)) and len(item) > 1 else 0.0
            geo_distances[str(member_id)] = dist
    except Exception:
        geo_distances = {}

    cutoff_dt = utc_now() - timedelta(seconds=settings.RIDER_OFFLINE_SECONDS)
    stmt = select(Rider).where(
        Rider.is_online.is_(True),
        Rider.last_seen_at >= cutoff_dt,
        Rider.active_orders_count < Rider.capacity,
    )
    if geo_distances:
        candidate_ids = [rid for rid in geo_distances if rid not in excluded]
        if not candidate_ids:
            return []
        stmt = stmt.where(Rider.id.in_(candidate_ids))

    res = await db.execute(stmt)
    riders = list(res.scalars().all())

    ranked: list[tuple[Rider, float]] = []
    for rider in riders:
        if rider.id in excluded:
            continue
        alive = await redis.get(f"{RIDER_ALIVE_PREFIX}{rider.id}")
        if not alive:
            # Verify freshness if Redis doesn't have the alive key
            last_seen = _as_utc(rider.last_seen_at)
            if last_seen is None or (utc_now() - last_seen).total_seconds() > settings.RIDER_OFFLINE_SECONDS:
                continue
        if rider.id in geo_distances:
            dist_km = geo_distances[rider.id]
        elif rider.last_lat is not None and rider.last_lng is not None:
            dist_km = haversine_km(lat, lng, rider.last_lat, rider.last_lng)
        else:
            continue

        if dist_km <= radius_km:
            ranked.append((rider, round(dist_km, 4)))

    ranked.sort(key=lambda pair: (pair[1], pair[0].active_orders_count, pair[0].id))
    return ranked
