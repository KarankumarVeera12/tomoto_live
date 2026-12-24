"""Rider location ingestion and dispatch offer acceptance endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import CurrentActor, require_roles
from app.models import Rider, User, UserRole, utc_now
from app.schemas import (
    AcceptOfferResponse,
    AuthResponse,
    RiderCreateRequest,
    RiderLocationResponse,
    RiderLocationUpdateRequest,
    RiderOfferOut,
    RiderOffersResponse,
)
from app.security import ConflictError, ForbiddenError, create_access_token, hash_password
from app.services.dispatch_service import accept_offer, get_rider_offers, reject_offer
from app.services.location_service import update_rider_location

router = APIRouter(prefix="/api/riders", tags=["Riders"])


def _ensure_rider_access(actor: CurrentActor, rider_id: str) -> None:
    if actor.role != UserRole.ADMIN.value and actor.actor_id != rider_id:
        raise ForbiddenError("Cannot act on behalf of another rider", code="RIDER_FORBIDDEN")


@router.post(
    "",
    response_model=AuthResponse,
    status_code=201,
    summary="Create a rider account (admin only)",
)
async def create_rider_endpoint(
    payload: RiderCreateRequest,
    _admin: CurrentActor = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> AuthResponse:
    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("Email is already registered", code="EMAIL_EXISTS")

    now = utc_now()
    user_id = str(uuid.uuid4())
    rider_id = str(uuid.uuid4())
    user = User(
        id=user_id,
        email=payload.email,
        password_hash=hash_password(payload.password),
        role=UserRole.RIDER.value,
        name=payload.name,
        created_at=now,
    )
    rider = Rider(
        id=rider_id,
        user_id=user_id,
        name=payload.name,
        capacity=payload.capacity,
        active_orders_count=0,
        is_online=False,
        created_at=now,
    )
    db.add_all([user, rider])
    await db.commit()

    token = create_access_token(
        user_id=user_id,
        role=UserRole.RIDER.value,
        actor_id=rider_id,
    )
    return AuthResponse(
        access_token=token,
        user_id=user_id,
        role=UserRole.RIDER.value,
        actor_id=rider_id,
    )


@router.post(
    "/{rider_id}/location",
    response_model=RiderLocationResponse,
    summary="Ingest a rider GPS ping (every ~5s)",
)
async def update_rider_location_endpoint(
    rider_id: str,
    payload: RiderLocationUpdateRequest,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RiderLocationResponse:
    _ensure_rider_access(actor, rider_id)
    rider = await update_rider_location(
        db=db,
        rider_id=rider_id,
        lat=payload.lat,
        lng=payload.lng,
        speed_mps=payload.speed_mps,
        heading=payload.heading,
    )
    return RiderLocationResponse(
        rider_id=rider.id,
        lat=rider.last_lat or payload.lat,
        lng=rider.last_lng or payload.lng,
        is_online=rider.is_online,
        last_seen_at=rider.last_seen_at,
    )


@router.get(
    "/{rider_id}/offers",
    response_model=RiderOffersResponse,
    summary="List active dispatch offers for a rider",
)
async def list_rider_offers_endpoint(
    rider_id: str,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RiderOffersResponse:
    _ensure_rider_access(actor, rider_id)
    offers = await get_rider_offers(db=db, rider_id=rider_id)
    return RiderOffersResponse(
        offers=[
            RiderOfferOut(
                offer_id=o.id,
                order_id=o.order_id,
                status=o.status,
                distance_km=o.distance_km,
                expires_at=o.expires_at,
            )
            for o in offers
        ]
    )


@router.post(
    "/{rider_id}/offers/{offer_id}/accept",
    response_model=AcceptOfferResponse,
    summary="Accept a dispatch offer atomically",
)
async def accept_rider_offer_endpoint(
    rider_id: str,
    offer_id: str,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> AcceptOfferResponse:
    _ensure_rider_access(actor, rider_id)
    offer, order = await accept_offer(db=db, rider_id=rider_id, offer_id=offer_id)
    return AcceptOfferResponse(
        offer_id=offer.id,
        order_id=order.id,
        rider_id=rider_id,
        status=order.status,
        eta_seconds=order.eta_seconds,
    )


@router.post(
    "/{rider_id}/offers/{offer_id}/reject",
    response_model=RiderOfferOut,
    summary="Reject a dispatch offer and move dispatch to the next rider",
)
async def reject_rider_offer_endpoint(
    rider_id: str,
    offer_id: str,
    actor: CurrentActor = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RiderOfferOut:
    _ensure_rider_access(actor, rider_id)
    offer = await reject_offer(db=db, rider_id=rider_id, offer_id=offer_id)
    return RiderOfferOut(
        offer_id=offer.id,
        order_id=offer.order_id,
        status=offer.status,
        distance_km=offer.distance_km,
        expires_at=offer.expires_at,
    )
