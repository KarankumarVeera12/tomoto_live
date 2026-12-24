"""Tests for restaurant menu creation and browsing."""

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_restaurant_can_add_food_and_menu_is_public(client: AsyncClient):
    restaurant = await client.post(
        "/api/auth/register",
        json={
            "email": "menu-owner@tomato.test",
            "password": "secret",
            "role": "restaurant",
            "name": "Menu Owner",
        },
    )
    assert restaurant.status_code == 201
    restaurant_data = restaurant.json()

    created = await client.post(
        f"/api/restaurants/{restaurant_data['actor_id']}/menu",
        headers={"Authorization": f"Bearer {restaurant_data['access_token']}"},
        json={"name": "Tomato Soup", "description": "Fresh tomato soup", "price": 125.5},
    )
    assert created.status_code == 201
    food = created.json()
    assert food["restaurant_id"] == restaurant_data["actor_id"]
    assert food["name"] == "Tomato Soup"
    assert food["price"] == 125.5
    assert food["is_available"] is True

    listed = await client.get(f"/api/restaurants/{restaurant_data['actor_id']}/menu")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [food["id"]]


@pytest.mark.asyncio
async def test_customer_cannot_add_food_to_menu(client: AsyncClient):
    restaurant = await client.post(
        "/api/auth/register",
        json={"email": "menu-rest@tomato.test", "password": "secret", "role": "restaurant"},
    )
    customer = await client.post(
        "/api/auth/register",
        json={"email": "menu-customer@tomato.test", "password": "secret", "role": "customer"},
    )
    response = await client.post(
        f"/api/restaurants/{restaurant.json()['actor_id']}/menu",
        headers={"Authorization": f"Bearer {customer.json()['access_token']}"},
        json={"name": "Unauthorized Food", "price": 10},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN_ROLE"


@pytest.mark.asyncio
async def test_restaurant_cannot_add_food_to_another_restaurants_menu(client: AsyncClient):
    first = await client.post(
        "/api/auth/register",
        json={"email": "menu-first@tomato.test", "password": "secret", "role": "restaurant"},
    )
    second = await client.post(
        "/api/auth/register",
        json={"email": "menu-second@tomato.test", "password": "secret", "role": "restaurant"},
    )
    response = await client.post(
        f"/api/restaurants/{second.json()['actor_id']}/menu",
        headers={"Authorization": f"Bearer {first.json()['access_token']}"},
        json={"name": "Wrong Restaurant Food", "price": 10},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "RESTAURANT_FORBIDDEN"
