"""Tests for admin rider creation endpoint."""

import pytest
from httpx import AsyncClient


async def _bootstrap_admin(client: AsyncClient, email: str):
    return await client.post(
        "/api/auth/bootstrap-admin",
        headers={"X-Admin-Bootstrap-Key": "test-admin-bootstrap-key"},
        json={"email": email, "password": "secret", "name": "Test Admin"},
    )


@pytest.mark.asyncio
async def test_admin_can_create_rider_and_receive_rider_credentials(client: AsyncClient):
    admin = await _bootstrap_admin(client, "rider-admin@tomato.test")
    assert admin.status_code == 201
    response = await client.post(
        "/api/riders",
        headers={"Authorization": f"Bearer {admin.json()['access_token']}"},
        json={
            "email": "new-rider@tomato.test",
            "password": "rider-secret",
            "name": "New Rider",
            "capacity": 3,
        },
    )

    assert response.status_code == 201
    rider = response.json()
    assert rider["role"] == "rider"
    assert rider["actor_id"] != rider["user_id"]

    me = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {rider['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json() == {
        "user_id": rider["user_id"],
        "role": "rider",
        "actor_id": rider["actor_id"],
    }


@pytest.mark.asyncio
async def test_rider_creation_requires_admin(client: AsyncClient):
    payload = {
        "email": "blocked-rider@tomato.test",
        "password": "rider-secret",
        "name": "Blocked Rider",
    }

    unauthenticated = await client.post("/api/riders", json=payload)
    assert unauthenticated.status_code == 401

    customer = await client.post(
        "/api/auth/register",
        json={"email": "rider-customer@tomato.test", "password": "secret", "role": "customer"},
    )
    forbidden = await client.post(
        "/api/riders",
        headers={"Authorization": f"Bearer {customer.json()['access_token']}"},
        json=payload,
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "FORBIDDEN_ROLE"


@pytest.mark.asyncio
async def test_rider_creation_rejects_duplicate_email(client: AsyncClient):
    admin = await _bootstrap_admin(client, "duplicate-rider-admin@tomato.test")
    assert admin.status_code == 201
    headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
    payload = {
        "email": "duplicate-rider@tomato.test",
        "password": "rider-secret",
        "name": "Duplicate Rider",
    }

    first = await client.post("/api/riders", headers=headers, json=payload)
    second = await client.post("/api/riders", headers=headers, json=payload)
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "EMAIL_EXISTS"


@pytest.mark.asyncio
async def test_admin_bootstrap_requires_key_and_is_one_time(client: AsyncClient):
    payload = {"email": "bootstrap-admin@tomato.test", "password": "secret", "name": "First Admin"}
    invalid = await client.post(
        "/api/auth/bootstrap-admin",
        headers={"X-Admin-Bootstrap-Key": "wrong-key"},
        json=payload,
    )
    assert invalid.status_code == 401

    created = await client.post(
        "/api/auth/bootstrap-admin",
        headers={"X-Admin-Bootstrap-Key": "test-admin-bootstrap-key"},
        json=payload,
    )
    repeated = await client.post(
        "/api/auth/bootstrap-admin",
        headers={"X-Admin-Bootstrap-Key": "test-admin-bootstrap-key"},
        json={"email": "second-admin@tomato.test", "password": "secret", "name": "Second Admin"},
    )
    self_registered = await client.post(
        "/api/auth/register",
        json={"email": "public-admin@tomato.test", "password": "secret", "role": "admin"},
    )

    assert created.status_code == 201
    assert repeated.status_code == 409
    assert repeated.json()["error"]["code"] == "ADMIN_ALREADY_BOOTSTRAPPED"
    assert self_registered.status_code == 403
    assert self_registered.json()["error"]["code"] == "ADMIN_BOOTSTRAP_REQUIRED"
