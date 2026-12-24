"""Evaluation test hooks for seeding actors (riders, restaurants, customers)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_settings
from app.models import Restaurant, Rider, User, UserRole, utc_now
from app.schemas import EvalActorOut, EvalActorsRequest, EvalActorsResponse, EvalRiderOut
from app.security import ForbiddenError, create_access_token, hash_password
from app.services.location_service import seed_rider_location

router = APIRouter(prefix="/api/eval", tags=["Evaluation"])

_DUMMY_EVAL_HASH = hash_password("eval-actor-secret")


@router.post(
    "/actors",
    response_model=EvalActorsResponse,
    summary="Create test riders, restaurants, and customers near a coordinate (env-gated)",
)
async def create_eval_actors_endpoint(
    payload: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
) -> EvalActorsResponse:
    settings = get_settings()
    if not settings.ENABLE_EVAL_HOOKS:
        raise ForbiddenError(
            "Evaluation hooks are disabled on this deployment",
            code="EVAL_HOOKS_DISABLED",
        )

    now = utc_now()
    batch_tag = uuid.uuid4().hex[:8]
    riders_out: list[EvalRiderOut] = []
    restaurants_out: list[EvalActorOut] = []
    customers_out: list[EvalActorOut] = []
    rider_seeds: list[tuple[str, float, float]] = []

    for i in range(payload.riders):
        user_id = str(uuid.uuid4())
        rider_id = str(uuid.uuid4())
        lat = payload.near.lat + (i * 0.0001)
        lng = payload.near.lng + (i * 0.0001)

        db.add(
            User(
                id=user_id,
                email=f"eval_rider_{batch_tag}_{i}@tomato.test",
                password_hash=_DUMMY_EVAL_HASH,
                role=UserRole.RIDER.value,
                name=f"Eval Rider {i + 1}",
                created_at=now,
            )
        )
        db.add(
            Rider(
                id=rider_id,
                user_id=user_id,
                name=f"Eval Rider {i + 1}",
                capacity=payload.rider_capacity,
                active_orders_count=0,
                is_online=True,
                last_lat=lat,
                last_lng=lng,
                last_seen_at=now,
                created_at=now,
            )
        )
        rider_seeds.append((rider_id, lat, lng))
        token = create_access_token(
            user_id=user_id,
            role=UserRole.RIDER.value,
            actor_id=rider_id,
        )
        riders_out.append(
            EvalRiderOut(id=rider_id, token=token, capacity=payload.rider_capacity)
        )

    for i in range(payload.restaurants):
        user_id = str(uuid.uuid4())
        rest_id = str(uuid.uuid4())
        db.add(
            User(
                id=user_id,
                email=f"eval_rest_{batch_tag}_{i}@tomato.test",
                password_hash=_DUMMY_EVAL_HASH,
                role=UserRole.RESTAURANT.value,
                name=f"Eval Restaurant {i + 1}",
                created_at=now,
            )
        )
        db.add(
            Restaurant(
                id=rest_id,
                owner_user_id=user_id,
                name=f"Eval Restaurant {i + 1}",
                lat=payload.near.lat,
                lng=payload.near.lng,
                is_open=True,
                created_at=now,
            )
        )
        token = create_access_token(
            user_id=user_id,
            role=UserRole.RESTAURANT.value,
            actor_id=rest_id,
        )
        restaurants_out.append(EvalActorOut(id=rest_id, token=token))

    for i in range(payload.customers):
        user_id = str(uuid.uuid4())
        db.add(
            User(
                id=user_id,
                email=f"eval_cust_{batch_tag}_{i}@tomato.test",
                password_hash=_DUMMY_EVAL_HASH,
                role=UserRole.CUSTOMER.value,
                name=f"Eval Customer {i + 1}",
                created_at=now,
            )
        )
        token = create_access_token(
            user_id=user_id,
            role=UserRole.CUSTOMER.value,
            actor_id=user_id,
        )
        customers_out.append(EvalActorOut(id=user_id, token=token))

    await db.commit()

    for rider_id, lat, lng in rider_seeds:
        await seed_rider_location(rider_id, lat, lng)

    return EvalActorsResponse(
        riders=riders_out,
        restaurants=restaurants_out,
        customers=customers_out,
    )
