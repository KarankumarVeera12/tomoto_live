"""Tests for M1 (Auth, Roles, Validation, Eval Hook) and M2 (Order State Machine, Idempotency)."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from tests.conftest import sign_webhook_payload


@pytest.mark.asyncio
async def test_eval_actors_contract_and_env_flag(client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 3,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["riders"]) == 2
    assert len(data["restaurants"]) == 1
    assert len(data["customers"]) == 1
    assert set(data["riders"][0].keys()) == {"id", "token", "capacity"}
    assert data["riders"][0]["capacity"] == 3
    assert set(data["restaurants"][0].keys()) == {"id", "token"}
    assert set(data["customers"][0].keys()) == {"id", "token"}

    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
    from app.database import get_settings

    get_settings.cache_clear()
    blocked = await client.post(
        "/api/eval/actors",
        json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "EVAL_HOOKS_DISABLED"
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_auth_roles_and_consistent_error_format(client: AsyncClient):
    # Unauthenticated request -> consistent error format
    unauth = await client.post("/api/orders", json={"restaurant_id": "x", "total": 100})
    assert unauth.status_code == 401
    err = unauth.json()
    assert "error" in err
    assert set(err["error"].keys()) == {"code", "message", "details"}

    # Register actors via auth endpoints
    cust = await client.post(
        "/api/auth/register",
        json={"email": "c1@tomato.test", "password": "secret", "role": "customer"},
    )
    rest = await client.post(
        "/api/auth/register",
        json={"email": "r1@tomato.test", "password": "secret", "role": "restaurant", "lat": 12.97, "lng": 77.59},
    )
    assert cust.status_code == 201
    assert rest.status_code == 201
    cust_token = cust.json()["access_token"]
    rest_token = rest.json()["access_token"]
    rest_id = rest.json()["actor_id"]

    # Validation error (negative total) -> consistent 422 format
    bad_order = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_token}"},
        json={"restaurant_id": rest_id, "total": -50},
    )
    assert bad_order.status_code == 422
    assert bad_order.json()["error"]["code"] == "VALIDATION_ERROR"

    # Restaurant role cannot place customer orders -> 403
    forbidden = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {rest_token}"},
        json={"restaurant_id": rest_id, "total": 200},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "FORBIDDEN_ROLE"


@pytest.mark.asyncio
async def test_idempotent_order_creation_and_state_machine(client: AsyncClient):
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
    cust_token = actors["customers"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]
    rest_token = actors["restaurants"][0]["token"]

    order_payload = {
        "restaurant_id": rest_id,
        "items": [{"name": "Paneer Tikka", "quantity": 2, "price": 150.0}],
        "delivery_lat": 12.98,
        "delivery_lng": 77.60,
    }

    # First order creation
    r1 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": "idem-order-1"},
        json=order_payload,
    )
    assert r1.status_code == 201
    o1 = r1.json()
    assert o1["status"] == "PLACED"
    assert o1["total"] == 300.0

    # Idempotent replay with same key & payload returns same order id
    r2 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": "idem-order-1"},
        json=order_payload,
    )
    assert r2.status_code == 200
    assert r2.json()["id"] == o1["id"]

    # Same key with different payload -> 409 conflict
    r3 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": "idem-order-1"},
        json={**order_payload, "total": 999.0},
    )
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Illegal jump PLACED -> READY blocked
    bad_jump = await client.post(
        f"/api/orders/{o1['id']}/status",
        headers={"Authorization": f"Bearer {rest_token}"},
        json={"status": "READY"},
    )
    assert bad_jump.status_code == 409
    assert bad_jump.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # Payment webhook succeeds -> transitions PLACED -> ACCEPTED
    wh_body = {"id": "evt_sm_1", "type": "payment.succeeded", "data": {"order_id": o1["id"], "amount": 300.0}}
    raw_body, sig = sign_webhook_payload(wh_body)
    wh_resp = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert wh_resp.status_code == 200
    assert wh_resp.json()["order_status"] == "ACCEPTED"

    # Customer can cancel ACCEPTED order before PICKED_UP
    cancel_resp = await client.post(
        f"/api/orders/{o1['id']}/status",
        headers={"Authorization": f"Bearer {cust_token}"},
        json={"status": "CANCELLED"},
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "CANCELLED"

    # Terminal CANCELLED cannot transition further
    after_cancel = await client.post(
        f"/api/orders/{o1['id']}/status",
        headers={"Authorization": f"Bearer {rest_token}"},
        json={"status": "READY"},
    )
    assert after_cancel.status_code == 409
