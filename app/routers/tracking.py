"""Real-time order tracking over Server-Sent Events (SSE) and WebSocket."""

from __future__ import annotations

import asyncio
import json
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory, get_db, get_redis, get_settings
from app.dependencies import CurrentActor, get_current_user
from app.models import OrderStatus, User
from app.security import UnauthorizedError, decode_access_token
from app.services.location_service import (
    TRACK_CHANNEL_PREFIX,
    get_rider_live_location,
    tracking_broker,
)
from app.services.order_service import get_order_authorized

router = APIRouter(tags=["Tracking"])

TERMINAL_STATUSES = {OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value}


def _format_sse(event_name: str, data: dict) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data)}\n\n"


async def _build_snapshot(db: AsyncSession, order) -> dict:
    rider_loc = None
    if order.rider_id:
        loc = await get_rider_live_location(db, order.rider_id)
        if loc:
            rider_loc = {"lat": loc["lat"], "lng": loc["lng"]}

    return {
        "event": "state",
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "rider_location": rider_loc,
        "eta_seconds": order.eta_seconds,
        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
    }


@router.get(
    "/api/orders/{order_id}/track",
    summary="Subscribe to live order status, rider location, and ETA updates via SSE",
)
async def track_order_sse(
    order_id: str,
    request: Request,
    actor: CurrentActor = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    order = await get_order_authorized(db=db, actor=actor, order_id=order_id)
    initial_snapshot = await _build_snapshot(db, order)
    settings = get_settings()

    async def event_generator() -> AsyncGenerator[str, None]:
        queue = tracking_broker.subscribe_local(order_id)
        pubsub = None
        redis_listener_task: asyncio.Task | None = None

        if not settings.USE_FAKE_REDIS:
            try:
                redis = await get_redis()
                pubsub = redis.pubsub()
                await pubsub.subscribe(f"{TRACK_CHANNEL_PREFIX}{order_id}")

                async def _forward_redis() -> None:
                    async for msg in pubsub.listen():
                        if msg.get("type") == "message":
                            try:
                                payload = json.loads(msg["data"])
                                if not queue.full():
                                    await queue.put(payload)
                            except Exception:
                                pass

                redis_listener_task = asyncio.create_task(_forward_redis())
            except Exception:
                pubsub = None

        try:
            yield _format_sse("state", initial_snapshot)
            if initial_snapshot["status"] in TERMINAL_STATUSES:
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    event_name = str(event.get("event", "update"))
                    yield _format_sse(event_name, event)
                    if event.get("status") in TERMINAL_STATUSES:
                        break
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            tracking_broker.unsubscribe_local(order_id, queue)
            if redis_listener_task is not None:
                redis_listener_task.cancel()
            if pubsub is not None:
                try:
                    await pubsub.unsubscribe(f"{TRACK_CHANNEL_PREFIX}{order_id}")
                    await pubsub.aclose()
                except Exception:
                    pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.websocket("/ws/orders/{order_id}/track")
async def track_order_websocket(
    websocket: WebSocket,
    order_id: str,
    token: str | None = Query(default=None),
) -> None:
    """Optional WebSocket tracking channel for clients preferring WS over SSE."""
    raw_token = token
    if not raw_token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header.split(" ", 1)[1].strip()

    if not raw_token:
        await websocket.close(code=4401)
        return

    try:
        payload = decode_access_token(raw_token)
    except UnauthorizedError:
        await websocket.close(code=4401)
        return

    actor = CurrentActor(
        user_id=payload.sub,
        role=payload.role,
        actor_id=payload.actor_id or payload.sub,
    )

    async with async_session_factory() as db:
        user_res = await db.execute(select(User).where(User.id == actor.user_id))
        if user_res.scalar_one_or_none() is None:
            await websocket.close(code=4401)
            return
        try:
            order = await get_order_authorized(db=db, actor=actor, order_id=order_id)
        except Exception:
            await websocket.close(code=4403)
            return
        snapshot = await _build_snapshot(db, order)

    await websocket.accept()
    queue = tracking_broker.subscribe_local(order_id)
    settings = get_settings()
    pubsub = None
    redis_listener_task: asyncio.Task | None = None

    if not settings.USE_FAKE_REDIS:
        try:
            redis = await get_redis()
            pubsub = redis.pubsub()
            await pubsub.subscribe(f"{TRACK_CHANNEL_PREFIX}{order_id}")

            async def _forward_redis_ws() -> None:
                async for msg in pubsub.listen():
                    if msg.get("type") == "message":
                        try:
                            event_payload = json.loads(msg["data"])
                            if not queue.full():
                                await queue.put(event_payload)
                        except Exception:
                            pass

            redis_listener_task = asyncio.create_task(_forward_redis_ws())
        except Exception:
            pubsub = None

    try:
        await websocket.send_json(snapshot)
        if snapshot["status"] in TERMINAL_STATUSES:
            return
        while True:
            event = await queue.get()
            await websocket.send_json(event)
            if event.get("status") in TERMINAL_STATUSES:
                break
    except WebSocketDisconnect:
        pass
    finally:
        tracking_broker.unsubscribe_local(order_id, queue)
        if redis_listener_task is not None:
            redis_listener_task.cancel()
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(f"{TRACK_CHANNEL_PREFIX}{order_id}")
                await pubsub.aclose()
            except Exception:
                pass
