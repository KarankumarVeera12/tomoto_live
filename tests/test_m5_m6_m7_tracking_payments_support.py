"""Tests for M5 (Live SSE Tracking & ETA), M6 (Signed Webhooks), and M7 (AI Support)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from app.database import async_session_factory
from app.models import Order, utc_now
from tests.conftest import sign_webhook_payload


@pytest.mark.asyncio
async def test_m6_payment_webhook_signature_idempotency_and_accept_gate(client: AsyncClient):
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
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "pay-1"},
            json={"restaurant_id": rest["id"], "total": 450.0},
        )
    ).json()

    # Restaurant CANNOT accept before payment succeeds
    premature = await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "ACCEPTED"},
    )
    assert premature.status_code == 402
    assert premature.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Bad signature rejected
    wh_payload = {"id": "evt_pay_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 450.0}}
    raw_body, _ = sign_webhook_payload(wh_payload)
    bad_sig = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"X-Signature": "t=1700000000,v1=deadbeef"},
    )
    assert bad_sig.status_code == 401

    # Valid signature processes payment and accepts order
    raw_body, valid_sig = sign_webhook_payload(wh_payload)
    ok_resp = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"X-Signature": valid_sig},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["order_status"] == "ACCEPTED"
    assert ok_resp.json()["payment_status"] == "SUCCEEDED"
    assert ok_resp.json()["idempotent_replay"] is False

    # Duplicate webhook event id is idempotent
    replay_resp = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"X-Signature": valid_sig},
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["idempotent_replay"] is True


@pytest.mark.asyncio
async def test_local_mock_payment_is_server_signed_and_disabled_in_production(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 0,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
            },
        )
    ).json()
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {customer['token']}"},
            json={"restaurant_id": restaurant["id"], "total": 42.0},
        )
    ).json()

    paid = await client.post("/api/payments/mock-success", json={"order_id": order["id"]})
    assert paid.status_code == 200
    assert paid.json()["order_status"] == "ACCEPTED"
    assert paid.json()["payment_status"] == "SUCCEEDED"

    monkeypatch.setenv("APP_ENV", "production")
    from app.database import get_settings

    get_settings.cache_clear()
    blocked = await client.post("/api/payments/mock-success", json={"order_id": order["id"]})
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "MOCK_PAYMENT_DISABLED"


@pytest.mark.asyncio
async def test_m5_live_sse_tracking_and_eta_updates(client: AsyncClient):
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

    # Rider starts 2 km away
    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9900, "lng": 77.5946},
    )

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sse-1"},
            json={
                "restaurant_id": rest["id"],
                "total": 350.0,
                "delivery_lat": 12.9600,
                "delivery_lng": 77.5946,
            },
        )
    ).json()
    raw_body, sig = sign_webhook_payload(
        {"id": "evt_sse_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 350.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})

    events_collected: list[dict] = []

    async def _consume_sse():
        async with client.stream(
            "GET",
            f"/api/orders/{order['id']}/track",
            headers={"Authorization": f"Bearer {cust['token']}"},
        ) as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    events_collected.append(json.loads(line[6:]))
                    if events_collected[-1].get("status") == "DELIVERED":
                        break

    sse_task = asyncio.create_task(_consume_sse())
    await asyncio.sleep(0.1)

    # Mark READY -> async worker offers to rider
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rest['token']}"},
        json={"status": "READY"},
    )

    # Wait for offer and accept
    offer_id = None
    for _ in range(40):
        offers = (
            await client.get(
                f"/api/riders/{rider['id']}/offers",
                headers={"Authorization": f"Bearer {rider['token']}"},
            )
        ).json()["offers"]
        if offers:
            offer_id = offers[0]["offer_id"]
            break
        await asyncio.sleep(0.05)
    assert offer_id is not None

    await client.post(
        f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    # Pick up order
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "PICKED_UP"},
    )
    # Rider moves closer to dropoff -> ETA decreases
    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9680, "lng": 77.5946},
    )
    await client.post(
        f"/api/riders/{rider['id']}/location",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"lat": 12.9610, "lng": 77.5946},
    )
    # Deliver order -> closes stream
    await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "DELIVERED"},
    )

    await asyncio.wait_for(sse_task, timeout=5.0)
    event_types = [e.get("event") for e in events_collected]
    assert "state" in event_types
    assert "rider_assigned" in event_types
    assert "rider_location" in event_types

    location_events = [e for e in events_collected if e.get("event") == "rider_location"]
    assert len(location_events) >= 2
    assert location_events[-1]["eta_seconds"] < location_events[0]["eta_seconds"]
    assert events_collected[-1]["status"] == "DELIVERED"
    assert events_collected[-1]["eta_seconds"] == 0


@pytest.mark.asyncio
async def test_m7_ai_support_grounded_tool_calls_and_delay_classification(client: AsyncClient):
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
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sup-1"},
            json={"restaurant_id": rest["id"], "total": 200.0},
        )
    ).json()
    raw_body, sig = sign_webhook_payload(
        {"id": "evt_sup_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 200.0}}
    )
    await client.post("/api/payments/webhook", content=raw_body, headers={"X-Signature": sig})

    # Simulate long restaurant prep (>15 min)
    async with async_session_factory() as db:
        await db.execute(
            update(Order)
            .where(Order.id == order["id"])
            .values(accepted_at=utc_now() - timedelta(minutes=25))
        )
        await db.commit()

    ask_resp = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {cust['token']}"},
        json={"order_id": order["id"], "question": "Where is my order and why is it late?"},
    )
    assert ask_resp.status_code == 200
    body = ask_resp.json()
    assert body["status"] == "ACCEPTED"
    assert body["delay_reason"] == "RESTAURANT_PREP_DELAY"
    assert "ACCEPTED" in body["answer"]
    assert len(body["tool_calls"]) == 4
    tool_names = [t["tool"] for t in body["tool_calls"]]
    assert "get_order_status" in tool_names
    assert "classify_delay_reason" in tool_names

    # Admin ops delay breakdown
    admin_resp = await client.post(
        "/api/auth/bootstrap-admin",
        headers={"X-Admin-Bootstrap-Key": "test-admin-bootstrap-key"},
        json={"email": "ops@tomato.test", "password": "secret", "name": "Ops Admin"},
    )
    admin_token = admin_resp.json()["access_token"]
    ops_resp = await client.get(
        "/api/support/ops/delays",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert ops_resp.status_code == 200
    assert ops_resp.json()["breakdown"]["RESTAURANT_PREP_DELAY"] >= 1


@pytest.mark.asyncio
async def test_openapi_docs_health_and_celery_registration(client: AsyncClient):
    health = await client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    index_resp = await client.get("/")
    assert index_resp.status_code == 200
    assert "Tomato Live" in index_resp.text

    css_resp = await client.get("/static/styles.css")
    assert css_resp.status_code == 200
    js_resp = await client.get("/static/app.js")
    assert js_resp.status_code == 200

    docs = await client.get("/docs")
    assert docs.status_code == 200

    openapi = await client.get("/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    for required_path in [
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/orders/{order_id}/track",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/payments/webhook",
        "/api/support/ask",
        "/api/eval/actors",
    ]:
        assert required_path in paths

    from app.workers.celery_app import celery_app

    assert "app.workers.dispatch_worker.dispatch_order_task" in celery_app.tasks
    assert "app.workers.dispatch_worker.expire_offer_task" in celery_app.tasks

    # Also verify role-scoped GET /api/orders
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    created = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "list-1"},
        json={"restaurant_id": rest["id"], "total": 99.0},
    )
    assert created.status_code == 201
    listed = await client.get("/api/orders", headers={"Authorization": f"Bearer {cust['token']}"})
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["id"] == created.json()["id"]
