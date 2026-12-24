"""Order creation, retrieval, and state-machine status transition endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import CurrentActor, get_current_user, require_roles
from app.models import OrderStatus, UserRole
from app.schemas import OrderCreateRequest, OrderResponse, OrderStatusUpdateRequest
from app.services.order_service import (
    create_order,
    get_order_authorized,
    list_orders_authorized,
    order_to_response,
    update_order_status,
)

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an order idempotently",
)
async def create_order_endpoint(
    payload: OrderCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentActor = Depends(require_roles(UserRole.CUSTOMER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    order, is_replay = await create_order(
        db=db,
        actor=actor,
        payload=payload,
        idempotency_key=idempotency_key,
    )
    if is_replay:
        response.status_code = status.HTTP_200_OK
    return order_to_response(order)


@router.get(
    "",
    response_model=list[OrderResponse],
    summary="List orders visible to the authenticated actor",
)
async def list_orders_endpoint(
    order_status: OrderStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    actor: CurrentActor = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[OrderResponse]:
    orders = await list_orders_authorized(db=db, actor=actor, status_filter=order_status, limit=limit)
    return [order_to_response(o) for o in orders]


@router.get(
    "/{order_id}",
    response_model=OrderResponse,
    summary="Get order details",
)
async def get_order_endpoint(
    order_id: str,
    actor: CurrentActor = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    order = await get_order_authorized(db=db, actor=actor, order_id=order_id)
    return order_to_response(order)


@router.post(
    "/{order_id}/status",
    response_model=OrderResponse,
    summary="Transition order status along the legal state machine",
)
async def update_order_status_endpoint(
    order_id: str,
    payload: OrderStatusUpdateRequest,
    actor: CurrentActor = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    order = await update_order_status(
        db=db,
        actor=actor,
        order_id=order_id,
        target_status=payload.status,
    )
    return order_to_response(order)
