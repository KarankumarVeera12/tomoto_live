"""Tests for M3 (Rider Locations & 60s Offline) and M4 (Async Dispatch, 30s Timeout, Concurrency)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from app.database import async_session_factory, get_redis, get_settings
from app.models import DispatchOffer, Order, Rider, utc_now
from app.services.location_service import RIDER_ALIVE_PREFIX, RIDERS_LAST_SEEN_KEY, sweep_offline_riders
from tests.conftest import sign_webhook_payload


async def _wait_for_offer(client: AsyncClient, rider_id: str, rider_token: str, timeout: float = 3.0) -> list[dict]:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(
            f"/api/riders/{rider_id}/offers",
            headers={"Authorization": f"Bearer {rider_token}"},
        )
        assert resp.status_code == 200
        offers = resp.json()["offers"]
        if offers:
            return offers
        await asyncio.sleep(0.05)
    return []


@pytest.mark.asyncio
async def test_nearest_rider_dispatch_and_60s_offline(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    r_far = actors["riders"][0]
    r_near = actors["riders"][1]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # Place r_far 3 km away, r_near 0.1 km away
    assert (
        await client.post(
            f"/api/riders/{r_far['id']}/location",
            headers={"Authorization": f"Bearer {r_far['token']}"},
            json={"lat": 12.9990, "lng": 77.5946},
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/riders/{r_near['id']}/location",
            headers={"Authorization": f"Bearer {r_near['token']}"},
            json={"lat": 12.9720, "lng": 77.5946},
        )
    ).status_code == 200

    # Simulate r_near going silent > 60s -> should go offline and NOT receive the offer
    redis = await get_redis()
    await redis.delete(f"{RIDER_ALIVE_PREFIX}{r_near['id']}")
    await redis.zadd(RIDERS_LAST_SEEN_KEY, {r_near["id"]: 1.0})
    async with async_session_factory() as db:
        await db.execute(
            update(Rider)
            .where(Rider.id == r_near["id"])
            .values(last_seen_at=utc_now() - timedelta(seconds=120))
        )
        await db.commit()
        swept = await sweep_offline_riders(db)
        assert swept >= 1

    # Verify r_near is offline in DB
    async with async_session_factory() as db:
        r_near_db = (await db.execute(select(Rider).where(Rider.id == r_near["id"]))).scalar_one()
        assert r_near_db.is_online is False

    # Create & pay order, mark READY -> should offer to r_far (only online rider)
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "m3-1"},
            json={"restaurant_id": rest["id"], "total": 250.0},
        )
    ).json()
    raw_body, sig = sign_webhook_payload(
        {"id": "evt_m3_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 250.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})

    ready_resp = await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )
    assert ready_resp.status_code == 200

    offers_far = await _wait_for_offer(client, r_far["id"], r_far["token"])
    assert len(offers_far) == 1
    assert offers_far[0]["order_id"] == order["id"]

    # r_near comes back online, and order 2 is created -> r_near (closer) wins!
    await client.post(
        f"/api/riders/{r_near['id']}/location",
        headers={"Authorization": f"Bearer {r_near['token']}"},
        json={"lat": 12.9717, "lng": 77.5946},
    )
    order2 = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "m3-2"},
            json={"restaurant_id": rest["id"], "total": 180.0},
        )
    ).json()
    raw2, sig2 = sign_webhook_payload(
        {"id": "evt_m3_2", "type": "payment.succeeded", "data": {"order_id": order2["id"], "amount": 180.0}}
    )
    await client.post("/api/payments/webhook", content=raw2, headers={"X-Signature": sig2})
    await client.post(
        f"/api/orders/{order2['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )
    offers_near = await _wait_for_offer(client, r_near["id"], r_near["token"])
    assert any(o["order_id"] == order2["id"] for o in offers_near)


@pytest.mark.asyncio
async def test_offer_timeout_moves_to_next_rider(client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OFFER_TIMEOUT_SECONDS", "1")
    get_settings.cache_clear()

    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    r1 = actors["riders"][0]
    r2 = actors["riders"][1]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # r1 closer than r2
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

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "timeout-1"},
            json={"restaurant_id": rest["id"], "total": 120.0},
        )
    ).json()
    raw_body, sig = sign_webhook_payload(
        {"id": "evt_to_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 120.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )

    # First offer goes to nearest rider r1
    offers_r1 = await _wait_for_offer(client, r1["id"], r1["token"])
    assert len(offers_r1) == 1

    # Wait >1s for offer to expire and sweeper to offer to r2
    offers_r2 = await _wait_for_offer(client, r2["id"], r2["token"], timeout=3.5)
    assert len(offers_r2) == 1
    assert offers_r2[0]["order_id"] == order["id"]

    # r2 accepts and succeeds
    acc = await client.post(
        f"/api/riders/{r2['id']}/offers/{offers_r2[0]['offer_id']}/accept",
        headers={"Authorization": f"Bearer {r2['token']}"},
    )
    assert acc.status_code == 200
    assert acc.json()["rider_id"] == r2["id"]

    monkeypatch.setenv("OFFER_TIMEOUT_SECONDS", "30")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_parallel_dispatch_never_two_riders_or_over_capacity(client: AsyncClient):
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

    # Create 2 orders and pay/ready them
    orders = []
    for idx in range(2):
        o = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"conc-{idx}"},
                json={"restaurant_id": rest["id"], "total": 100.0},
            )
        ).json()
        raw_body, sig = sign_webhook_payload(
            {"id": f"evt_conc_{idx}", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 100.0}}
        )
        await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})
        await client.post(
            f"/api/orders/{o['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )
        orders.append(o)

    # Seed two competing pending offers for order[0] across r1 and r2, and two offers for r1 across order[0] & order[1]
    async with async_session_factory() as db:
        o0_r1 = DispatchOffer(
            order_id=orders[0]["id"],
            rider_id=r1["id"],
            status="PENDING",
            distance_km=0.1,
            expires_at=utc_now() + timedelta(seconds=30),
        )
        o0_r2 = DispatchOffer(
            order_id=orders[0]["id"],
            rider_id=r2["id"],
            status="PENDING",
            distance_km=0.2,
            expires_at=utc_now() + timedelta(seconds=30),
        )
        o1_r1 = DispatchOffer(
            order_id=orders[1]["id"],
            rider_id=r1["id"],
            status="PENDING",
            distance_km=0.1,
            expires_at=utc_now() + timedelta(seconds=30),
        )
        db.add_all([o0_r1, o0_r2, o1_r1])
        await db.commit()
        await db.refresh(o0_r1)
        await db.refresh(o0_r2)
        await db.refresh(o1_r1)

    # Race r1 and r2 to accept the SAME order[0]
    res_a, res_b = await asyncio.gather(
        client.post(
            f"/api/riders/{r1['id']}/offers/{o0_r1.id}/accept",
            headers={"Authorization": f"Bearer {r1['token']}"},
        ),
        client.post(
            f"/api/riders/{r2['id']}/offers/{o0_r2.id}/accept",
            headers={"Authorization": f"Bearer {r2['token']}"},
        ),
    )
    statuses = sorted([res_a.status_code, res_b.status_code])
    assert statuses == [200, 409]

    # If r1 won order[0], r1 has capacity=1, so r1 accepting order[1] MUST fail with 409
    if res_a.status_code == 200:
        over_cap = await client.post(
            f"/api/riders/{r1['id']}/offers/{o1_r1.id}/accept",
            headers={"Authorization": f"Bearer {r1['token']}"},
        )
        assert over_cap.status_code == 409
        assert over_cap.json()["error"]["code"] == "RIDER_CAPACITY_EXCEEDED"

    # Verify DB invariants directly
    async with async_session_factory() as db:
        r1_db = (await db.execute(select(Rider).where(Rider.id == r1["id"]))).scalar_one()
        r2_db = (await db.execute(select(Rider).where(Rider.id == r2["id"]))).scalar_one()
        assert r1_db.active_orders_count <= r1_db.capacity
        assert r2_db.active_orders_count <= r2_db.capacity
        o0_db = (await db.execute(select(Order).where(Order.id == orders[0]["id"]))).scalar_one()
        assert o0_db.rider_id in (r1["id"], r2["id"])


@pytest.mark.asyncio
async def test_rider_capacity_two_and_release_on_delivery(client: AsyncClient):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # Create 3 orders, pay and mark READY
    order_ids = []
    for idx in range(3):
        o = (
            await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"cap2-{idx}"},
                json={"restaurant_id": rest["id"], "total": 100.0},
            )
        ).json()
        raw_body, sig = sign_webhook_payload(
            {"id": f"evt_cap2_{idx}", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 100.0}}
        )
        await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})
        await client.post(
            f"/api/orders/{o['id']}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )
        order_ids.append(o["id"])

    # Seed 3 offers for the single rider with capacity=2
    async with async_session_factory() as db:
        offers = [
            DispatchOffer(
                order_id=oid,
                rider_id=rider["id"],
                status="PENDING",
                distance_km=0.1,
                expires_at=utc_now() + timedelta(seconds=30),
            )
            for oid in order_ids
        ]
        db.add_all(offers)
        await db.commit()
        for off in offers:
            await db.refresh(off)

    # Accept 1st and 2nd -> both succeed
    a1 = await client.post(
        f"/api/riders/{rider['id']}/offers/{offers[0].id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    a2 = await client.post(
        f"/api/riders/{rider['id']}/offers/{offers[1].id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert a1.status_code == 200
    assert a2.status_code == 200

    # Accept 3rd while at capacity=2 -> rejected 409
    a3 = await client.post(
        f"/api/riders/{rider['id']}/offers/{offers[2].id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert a3.status_code == 409
    assert a3.json()["error"]["code"] == "RIDER_CAPACITY_EXCEEDED"

    # Deliver order 0 -> frees 1 slot
    await client.post(
        f"/api/orders/{order_ids[0]}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "PICKED_UP"},
    )
    await client.post(
        f"/api/orders/{order_ids[0]}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "DELIVERED"},
    )

    async with async_session_factory() as db:
        r_db = (await db.execute(select(Rider).where(Rider.id == rider["id"]))).scalar_one()
        assert r_db.active_orders_count == 1


@pytest.mark.asyncio
async def test_reject_offer_moves_immediately_and_waiting_order_recovers(client: AsyncClient):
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

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "rej-1"},
            json={"restaurant_id": rest["id"], "total": 150.0},
        )
    ).json()
    raw_body, sig = sign_webhook_payload(
        {"id": "evt_rej_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 150.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )

    # r1 gets offer and rejects -> r2 immediately gets offer
    offers_r1 = await _wait_for_offer(client, r1["id"], r1["token"])
    assert len(offers_r1) == 1
    rej = await client.post(
        f"/api/riders/{r1['id']}/offers/{offers_r1[0]['offer_id']}/reject",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "REJECTED"

    offers_r2 = await _wait_for_offer(client, r2["id"], r2["token"])
    assert len(offers_r2) == 1
    assert offers_r2[0]["order_id"] == order["id"]

    # r2 accepts (capacity 1 -> r2 now full), and order 2 is placed & READY while r1 rejected and r2 full
    await client.post(
        f"/api/riders/{r2['id']}/offers/{offers_r2[0]['offer_id']}/accept",
        headers={"Authorization": f"Bearer {r2['token']}"},
    )

    order2 = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "rej-2"},
            json={"restaurant_id": rest["id"], "total": 200.0},
        )
    ).json()
    raw2, sig2 = sign_webhook_payload(
        {"id": "evt_rej_2", "type": "payment.succeeded", "data": {"order_id": order2["id"], "amount": 200.0}}
    )
    await client.post("/api/payments/webhook", content=raw2, headers={"X-Signature": sig2})
    await client.post(
        f"/api/orders/{order2['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )

    # r1 gets order2 and accepts -> both riders full
    offers_r1_o2 = await _wait_for_offer(client, r1["id"], r1["token"])
    assert offers_r1_o2[0]["order_id"] == order2["id"]
    await client.post(
        f"/api/riders/{r1['id']}/offers/{offers_r1_o2[0]['offer_id']}/accept",
        headers={"Authorization": f"Bearer {r1['token']}"},
    )

    # order3 becomes READY while all riders are busy -> waits, then gets offered to r2 right after r2 delivers order1
    order3 = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "rej-3"},
            json={"restaurant_id": rest["id"], "total": 220.0},
        )
    ).json()
    raw3, sig3 = sign_webhook_payload(
        {"id": "evt_rej_3", "type": "payment.succeeded", "data": {"order_id": order3["id"], "amount": 220.0}}
    )
    await client.post("/api/payments/webhook", content=raw3, headers={"X-Signature": sig3})
    await client.post(
        f"/api/orders/{order3['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )
    await asyncio.sleep(0.2)
    assert (
        await client.get(f"/api/riders/{r2['id']}/offers", headers={"Authorization": f"Bearer {r2['token']}"})
    ).json()["offers"] == []

    # r2 picks up & delivers order1 -> frees capacity -> order3 automatically dispatched to r2
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {r2['token']}"},
        json={"status": "PICKED_UP"},
    )
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {r2['token']}"},
        json={"status": "DELIVERED"},
    )
    offers_r2_o3 = await _wait_for_offer(client, r2["id"], r2["token"])
    assert len(offers_r2_o3) == 1
    assert offers_r2_o3[0]["order_id"] == order3["id"]
