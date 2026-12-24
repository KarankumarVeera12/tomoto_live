"""Comprehensive edge-case, security isolation, concurrency stress, WebSocket, and AI delay tests."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from httpx import AsyncClient
from sqlalchemy import func, select, update

from app.database import async_session_factory, get_redis
from app.main import app
from app.models import DispatchOffer, Order, Rider, utc_now
from app.services.dispatch_service import get_local_dispatch_queue
from app.services.location_service import RIDER_ALIVE_PREFIX
from tests.conftest import sign_webhook_payload


@pytest.mark.asyncio
async def test_cross_actor_authorization_isolation(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 2,
                "customers": 2,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    cust_a, cust_b = actors["customers"]
    rest_a, rest_b = actors["restaurants"]
    rider_a, rider_b = actors["riders"]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_a['token']}", "Idempotency-Key": "iso-1"},
            json={"restaurant_id": rest_a["id"], "total": 180.0},
        )
    ).json()
    oid = order["id"]

    # Customer B cannot read, cancel, or ask support about Customer A's order
    assert (await client.get(f"/api/orders/{oid}", headers={"Authorization": f"Bearer {cust_b['token']}"})).status_code == 403
    assert (
        await client.post(
            f"/api/orders/{oid}/status",
            headers={"Authorization": f"Bearer {cust_b['token']}", "Content-Type": "application/json"},
            json={"status": "CANCELLED"},
        )
    ).status_code == 403
    assert (
        await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust_b['token']}"},
            json={"order_id": oid, "question": "Where is my order?"},
        )
    ).status_code == 403

    # Pay order -> ACCEPTED
    raw_body, sig = sign_webhook_payload(
        {"id": "evt_iso_1", "type": "payment.succeeded", "data": {"order_id": oid, "amount": 180.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})

    # Restaurant B cannot mark Restaurant A's order READY
    assert (
        await client.post(
            f"/api/orders/{oid}/status",
            headers={"Authorization": f"Bearer {rest_b['token']}"},
            json={"status": "READY"},
        )
    ).status_code == 403

    # Rider B cannot spoof Rider A's location
    assert (
        await client.post(
            f"/api/riders/{rider_a['id']}/location",
            headers={"Authorization": f"Bearer {rider_b['token']}"},
            json={"lat": 12.97, "lng": 77.59},
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_concurrent_idempotent_order_creation(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]

    payload = {"restaurant_id": rest["id"], "total": 299.0}
    headers = {"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "concurrent-idem-1"}

    responses = await asyncio.gather(
        *[client.post("/api/orders", headers=headers, json=payload) for _ in range(5)]
    )
    assert all(r.status_code in (200, 201) for r in responses)
    ids = {r.json()["id"] for r in responses}
    assert len(ids) == 1

    async with async_session_factory() as db:
        count = (await db.execute(select(func.count(Order.id)))).scalar_one()
        assert count == 1


@pytest.mark.asyncio
async def test_capacity_exceeded_cancels_offer_and_redispatches_to_next_rider(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 1,
            },
        )
    ).json()
    r1, r2 = actors["riders"]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # r1 is closer than r2
    await client.post(
        f"/api/riders/{r1['id']}/location",
        headers={"Authorization": f"Bearer {r1['token']}"},
        json={"lat": 12.9717, "lng": 77.5946},
    )
    await client.post(
        f"/api/riders/{r2['id']}/location",
        headers={"Authorization": f"Bearer {r2['token']}"},
        json={"lat": 12.9800, "lng": 77.5946},
    )

    # Create 2 orders, pay & mark READY
    orders = []
    for i in range(2):
        o = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"cap-re-{i}"},
                json={"restaurant_id": rest["id"], "total": 100.0},
            )
        ).json()
        raw_body, sig = sign_webhook_payload(
            {"id": f"evt_cap_re_{i}", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 100.0}}
        )
        await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})
        await client.post(
            f"/api/orders/{o['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )
        orders.append(o)

    await get_local_dispatch_queue().join()

    # Seed r1 as having accepted order 0 while also holding a pending offer for order 1
    async with async_session_factory() as db:
        await db.execute(update(Rider).where(Rider.id == r1["id"]).values(active_orders_count=1))
        await db.execute(
            update(DispatchOffer)
            .where(
                DispatchOffer.order_id.in_([orders[0]["id"], orders[1]["id"]]),
                DispatchOffer.status == "PENDING",
            )
            .values(status="CANCELLED", responded_at=utc_now())
        )
        await db.execute(update(Order).where(Order.id == orders[0]["id"]).values(rider_id=r1["id"]))
        stale_offer = DispatchOffer(
            order_id=orders[1]["id"],
            rider_id=r1["id"],
            status="PENDING",
            distance_km=0.1,
            expires_at=utc_now() + timedelta(seconds=30),
        )
        db.add(stale_offer)
        await db.commit()
        await db.refresh(stale_offer)

    # r1 tries to accept order 1 while at capacity=1 -> 409, cancels stale offer, immediately re-dispatches to r2
    res = await client.post(
        f"/api/riders/{r1['id']}/offers/{stale_offer.id}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "RIDER_CAPACITY_EXCEEDED"

    # Wait briefly for async worker to offer order 1 to r2
    offers_r2 = []
    for _ in range(30):
        offers_r2 = (
            await client.get(f"/api/riders/{r2['id']}/offers", headers={"Authorization": f"Bearer {r2['token']}"})
        ).json()["offers"]
        if offers_r2:
            break
        await asyncio.sleep(0.05)

    assert len(offers_r2) == 1
    assert offers_r2[0]["order_id"] == orders[1]["id"]


@pytest.mark.asyncio
async def test_payment_webhook_expired_invalid_json_and_failed_event(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "wh-edge-1"},
            json={"restaurant_id": rest["id"], "total": 150.0},
        )
    ).json()

    # 1. Expired timestamp (>300s) -> 401 SIGNATURE_EXPIRED
    payload = {"id": "evt_old", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 150.0}}
    raw_body, expired_sig = sign_webhook_payload(payload, ts=int(time.time()) - 600)
    resp_old = await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": expired_sig})
    assert resp_old.status_code == 401
    assert resp_old.json()["error"]["code"] == "SIGNATURE_EXPIRED"

    # 2. Invalid JSON -> 400 INVALID_WEBHOOK_PAYLOAD
    resp_bad = await client.post("/api/payments/webhook", content=b"{not-json", headers={"X-Signature": "t=1,v1=2"})
    assert resp_bad.status_code == 400
    assert resp_bad.json()["error"]["code"] == "INVALID_WEBHOOK_PAYLOAD"

    # 3. payment.failed keeps order PLACED and marks payment_status FAILED
    fail_payload = {"id": "evt_fail_1", "type": "payment.failed", "data": {"order_id": order["id"], "amount": 150.0}}
    raw_fail, sig_fail = sign_webhook_payload(fail_payload)
    resp_fail = await client.post("/api/payments/webhook", content=raw_fail, headers={"X-Signature": sig_fail})
    assert resp_fail.status_code == 200
    assert resp_fail.json()["order_status"] == "PLACED"
    assert resp_fail.json()["payment_status"] == "FAILED"


@pytest.mark.asyncio
async def test_all_ai_support_delay_classifications(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}},
        )
    ).json()
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    rider = actors["riders"][0]

    # Create order -> PLACED unpaid -> PAYMENT_PENDING
    o = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sup-all-1"},
            json={"restaurant_id": rest["id"], "total": 200.0},
        )
    ).json()
    s1 = (
        await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": o["id"], "question": "Why is it late?"},
        )
    ).json()
    assert s1["delay_reason"] == "PAYMENT_PENDING"

    # Pay -> ACCEPTED -> mark rider offline -> mark READY with no riders -> NO_RIDER_AVAILABLE
    redis = await get_redis()
    await redis.delete(f"{RIDER_ALIVE_PREFIX}{rider['id']}")
    async with async_session_factory() as db:
        await db.execute(update(Rider).where(Rider.id == rider["id"]).values(is_online=False))
        await db.commit()

    raw_body, sig = sign_webhook_payload(
        {"id": "evt_sup_all", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 200.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})
    await client.post(
        f"/api/orders/{o['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )
    await asyncio.sleep(0.1)

    s2 = (
        await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": o["id"], "question": "Where is my order?"},
        )
    ).json()
    assert s2["delay_reason"] == "NO_RIDER_AVAILABLE"

    # Cancel -> CANCELLED
    await client.post(
        f"/api/orders/{o['id']}/status",
        headers={"Authorization": f"Bearer {cust['token']}"},
        json={"status": "CANCELLED"},
    )
    s3 = (
        await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": o["id"], "question": "Where is my order?"},
        )
    ).json()
    assert s3["delay_reason"] == "CANCELLED"


def test_websocket_tracking_endpoint():
    with TestClient(app) as tc:
        actors = tc.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        ).json()
        cust = actors["customers"][0]
        rest = actors["restaurants"][0]

        order = tc.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "ws-1"},
            json={"restaurant_id": rest["id"], "total": 120.0},
        ).json()

        with tc.websocket_connect(f"/ws/orders/{order['id']}/track?token={cust['token']}") as ws:
            snap = ws.receive_json()
            assert snap["event"] == "state"
            assert snap["order_id"] == order["id"]
            assert snap["status"] == "PLACED"
