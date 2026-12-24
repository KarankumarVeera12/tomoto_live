"""Order lifecycle, idempotent creation, and state machine transitions."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import CurrentActor
from app.models import (
    DispatchOffer,
    OfferStatus,
    Order,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    UserRole,
    utc_now,
)
from app.schemas import OrderCreateRequest, OrderResponse
from app.security import ConflictError, ForbiddenError, NotFoundError, PaymentRequiredError
from app.services.dispatch_service import enqueue_dispatch, sweep_unassigned_ready_orders
from app.services.location_service import estimate_eta_seconds, get_rider_live_location, tracking_broker

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    OrderStatus.PLACED.value: {OrderStatus.ACCEPTED.value, OrderStatus.CANCELLED.value},
    OrderStatus.ACCEPTED.value: {OrderStatus.READY.value, OrderStatus.CANCELLED.value},
    OrderStatus.READY.value: {OrderStatus.PICKED_UP.value, OrderStatus.CANCELLED.value},
    OrderStatus.PICKED_UP.value: {OrderStatus.DELIVERED.value},
    OrderStatus.DELIVERED.value: set(),
    OrderStatus.CANCELLED.value: set(),
}


def order_to_response(order: Order) -> OrderResponse:
    """Convert an Order ORM entity into the public OrderResponse schema."""
    return OrderResponse(
        id=order.id,
        customer_id=order.customer_id,
        restaurant_id=order.restaurant_id,
        rider_id=order.rider_id,
        status=order.status,
        payment_status=order.payment_status,
        items=order.items_json or [],
        total=order.total,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        eta_seconds=order.eta_seconds,
        delay_reason=order.delay_reason,
        placed_at=order.placed_at,
        accepted_at=order.accepted_at,
        ready_at=order.ready_at,
        picked_up_at=order.picked_up_at,
        delivered_at=order.delivered_at,
        cancelled_at=order.cancelled_at,
        updated_at=order.updated_at,
    )


def _compute_request_hash(payload: OrderCreateRequest) -> str:
    canonical = {
        "restaurant_id": payload.restaurant_id,
        "items": [item.model_dump() for item in payload.items],
        "total": payload.total,
        "delivery_lat": payload.delivery_lat,
        "delivery_lng": payload.delivery_lng,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def create_order(
    db: AsyncSession,
    actor: CurrentActor,
    payload: OrderCreateRequest,
    idempotency_key: str | None = None,
) -> tuple[Order, bool]:
    """Create an order idempotently for the authenticated customer."""
    request_hash = _compute_request_hash(payload)

    if idempotency_key:
        existing_res = await db.execute(
            select(Order).where(
                Order.customer_id == actor.user_id,
                Order.idempotency_key == idempotency_key,
            )
        )
        existing = existing_res.scalar_one_or_none()
        if existing is not None:
            if existing.request_hash != request_hash:
                raise ConflictError(
                    "Idempotency-Key was already used with a different payload",
                    code="IDEMPOTENCY_CONFLICT",
                )
            return existing, True

    rest_res = await db.execute(select(Restaurant).where(Restaurant.id == payload.restaurant_id))
    restaurant = rest_res.scalar_one_or_none()
    if restaurant is None:
        raise NotFoundError(f"Restaurant '{payload.restaurant_id}' not found", code="RESTAURANT_NOT_FOUND")

    delivery_lat = payload.delivery_lat if payload.delivery_lat is not None else restaurant.lat + 0.01
    delivery_lng = payload.delivery_lng if payload.delivery_lng is not None else restaurant.lng + 0.01

    initial_eta = estimate_eta_seconds(
        rider_lat=None,
        rider_lng=None,
        pickup_lat=restaurant.lat,
        pickup_lng=restaurant.lng,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        order_status=OrderStatus.PLACED.value,
    )

    now = utc_now()
    order = Order(
        customer_id=actor.user_id,
        restaurant_id=restaurant.id,
        status=OrderStatus.PLACED.value,
        payment_status=PaymentStatus.PENDING.value,
        items_json=[item.model_dump() for item in payload.items],
        total=float(payload.total or 0.0),
        pickup_lat=restaurant.lat,
        pickup_lng=restaurant.lng,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        eta_seconds=initial_eta,
        promised_eta_seconds=payload.promised_eta_seconds,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        placed_at=now,
        updated_at=now,
    )
    db.add(order)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if idempotency_key:
            dup_res = await db.execute(
                select(Order).where(
                    Order.customer_id == actor.user_id,
                    Order.idempotency_key == idempotency_key,
                )
            )
            dup = dup_res.scalar_one_or_none()
            if dup is not None:
                if dup.request_hash != request_hash:
                    raise ConflictError(
                        "Idempotency-Key was already used with a different payload",
                        code="IDEMPOTENCY_CONFLICT",
                    )
                return dup, True
        raise

    await db.refresh(order)
    return order, False


async def get_order_authorized(db: AsyncSession, actor: CurrentActor, order_id: str) -> Order:
    """Fetch an order and enforce access control for customer, restaurant, rider, or admin."""
    res = await db.execute(select(Order).where(Order.id == order_id))
    order = res.scalar_one_or_none()
    if order is None:
        raise NotFoundError(f"Order '{order_id}' not found", code="ORDER_NOT_FOUND")

    if actor.role == UserRole.ADMIN.value:
        return order
    if actor.role == UserRole.CUSTOMER.value and order.customer_id == actor.user_id:
        return order
    if actor.role == UserRole.RESTAURANT.value and order.restaurant_id == actor.actor_id:
        return order
    if actor.role == UserRole.RIDER.value:
        if order.rider_id == actor.actor_id:
            return order
        offer_res = await db.execute(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.rider_id == actor.actor_id,
            )
        )
        if offer_res.scalar_one_or_none() is not None:
            return order

    raise ForbiddenError("You do not have access to this order", code="ORDER_FORBIDDEN")


async def list_orders_authorized(
    db: AsyncSession,
    actor: CurrentActor,
    status_filter: OrderStatus | None = None,
    limit: int = 50,
) -> list[Order]:
    """List orders visible to the authenticated actor."""
    stmt = select(Order).order_by(Order.placed_at.desc()).limit(limit)
    if status_filter is not None:
        stmt = stmt.where(Order.status == status_filter.value)

    if actor.role == UserRole.CUSTOMER.value:
        stmt = stmt.where(Order.customer_id == actor.user_id)
    elif actor.role == UserRole.RESTAURANT.value:
        stmt = stmt.where(Order.restaurant_id == actor.actor_id)
    elif actor.role == UserRole.RIDER.value:
        stmt = stmt.where(Order.rider_id == actor.actor_id)

    res = await db.execute(stmt)
    return list(res.scalars().all())


async def update_order_status(
    db: AsyncSession,
    actor: CurrentActor,
    order_id: str,
    target_status: OrderStatus,
) -> Order:
    """Validate and apply an order state machine transition, triggering async dispatch on READY."""
    res = await db.execute(select(Order).where(Order.id == order_id))
    order = res.scalar_one_or_none()
    if order is None:
        raise NotFoundError(f"Order '{order_id}' not found", code="ORDER_NOT_FOUND")

    new_status = target_status.value
    current_status = order.status

    # Idempotent accept if already accepted after payment succeeded
    if (
        current_status == OrderStatus.ACCEPTED.value
        and new_status == OrderStatus.ACCEPTED.value
        and order.payment_status == PaymentStatus.SUCCEEDED.value
        and actor.role in (UserRole.RESTAURANT.value, UserRole.ADMIN.value)
    ):
        if actor.role == UserRole.RESTAURANT.value and order.restaurant_id != actor.actor_id:
            raise ForbiddenError("Restaurant does not own this order", code="ORDER_FORBIDDEN")
        return order

    allowed_next = ALLOWED_TRANSITIONS.get(current_status, set())
    if new_status not in allowed_next:
        raise ConflictError(
            f"Illegal order transition from '{current_status}' to '{new_status}'",
            code="INVALID_STATE_TRANSITION",
            details={"current_status": current_status, "requested_status": new_status},
        )

    # Role authorization & domain rules per transition
    if new_status == OrderStatus.ACCEPTED.value:
        if actor.role not in (UserRole.RESTAURANT.value, UserRole.ADMIN.value):
            raise ForbiddenError("Only the restaurant or admin can accept orders", code="FORBIDDEN_TRANSITION")
        if actor.role == UserRole.RESTAURANT.value and order.restaurant_id != actor.actor_id:
            raise ForbiddenError("Restaurant does not own this order", code="ORDER_FORBIDDEN")
        if order.payment_status != PaymentStatus.SUCCEEDED.value:
            raise PaymentRequiredError(
                "Order cannot be accepted before payment succeeds",
                code="PAYMENT_REQUIRED",
            )

    elif new_status == OrderStatus.READY.value:
        if actor.role not in (UserRole.RESTAURANT.value, UserRole.ADMIN.value):
            raise ForbiddenError("Only the restaurant or admin can mark orders READY", code="FORBIDDEN_TRANSITION")
        if actor.role == UserRole.RESTAURANT.value and order.restaurant_id != actor.actor_id:
            raise ForbiddenError("Restaurant does not own this order", code="ORDER_FORBIDDEN")

    elif new_status == OrderStatus.PICKED_UP.value:
        if actor.role not in (UserRole.RIDER.value, UserRole.ADMIN.value):
            raise ForbiddenError("Only the assigned rider or admin can mark orders PICKED_UP", code="FORBIDDEN_TRANSITION")
        if order.rider_id is None:
            raise ConflictError("Cannot mark PICKED_UP before a rider is assigned", code="RIDER_NOT_ASSIGNED")
        if actor.role == UserRole.RIDER.value and order.rider_id != actor.actor_id:
            raise ForbiddenError("Only the assigned rider can pick up this order", code="ORDER_FORBIDDEN")

    elif new_status == OrderStatus.DELIVERED.value:
        if actor.role not in (UserRole.RIDER.value, UserRole.ADMIN.value):
            raise ForbiddenError("Only the assigned rider or admin can mark orders DELIVERED", code="FORBIDDEN_TRANSITION")
        if order.rider_id is None:
            raise ConflictError("Cannot mark DELIVERED without an assigned rider", code="RIDER_NOT_ASSIGNED")
        if actor.role == UserRole.RIDER.value and order.rider_id != actor.actor_id:
            raise ForbiddenError("Only the assigned rider can deliver this order", code="ORDER_FORBIDDEN")

    elif new_status == OrderStatus.CANCELLED.value:
        if actor.role == UserRole.CUSTOMER.value and order.customer_id != actor.user_id:
            raise ForbiddenError("Customer does not own this order", code="ORDER_FORBIDDEN")
        elif actor.role == UserRole.RESTAURANT.value and order.restaurant_id != actor.actor_id:
            raise ForbiddenError("Restaurant does not own this order", code="ORDER_FORBIDDEN")
        elif actor.role == UserRole.RIDER.value:
            raise ForbiddenError("Riders cannot cancel orders", code="FORBIDDEN_TRANSITION")

    now = utc_now()
    order.status = new_status
    order.updated_at = now

    if new_status == OrderStatus.ACCEPTED.value:
        order.accepted_at = now
    elif new_status == OrderStatus.READY.value:
        order.ready_at = now
    elif new_status == OrderStatus.PICKED_UP.value:
        order.picked_up_at = now
        if order.rider_id:
            loc = await get_rider_live_location(db, order.rider_id)
            if loc:
                order.eta_seconds = estimate_eta_seconds(
                    rider_lat=loc["lat"],
                    rider_lng=loc["lng"],
                    pickup_lat=order.pickup_lat,
                    pickup_lng=order.pickup_lng,
                    delivery_lat=order.delivery_lat,
                    delivery_lng=order.delivery_lng,
                    order_status=OrderStatus.PICKED_UP.value,
                    speed_mps=loc.get("speed_mps"),
                )
    elif new_status == OrderStatus.DELIVERED.value:
        order.delivered_at = now
        order.eta_seconds = 0
        if order.rider_id:
            await db.execute(
                update(Rider)
                .where(Rider.id == order.rider_id, Rider.active_orders_count > 0)
                .values(active_orders_count=Rider.active_orders_count - 1)
            )
    elif new_status == OrderStatus.CANCELLED.value:
        order.cancelled_at = now
        order.eta_seconds = 0
        if order.rider_id:
            await db.execute(
                update(Rider)
                .where(Rider.id == order.rider_id, Rider.active_orders_count > 0)
                .values(active_orders_count=Rider.active_orders_count - 1)
            )
        await db.execute(
            update(DispatchOffer)
            .where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.status == OfferStatus.PENDING.value,
            )
            .values(status=OfferStatus.CANCELLED.value, responded_at=now)
        )

    await db.commit()
    await db.refresh(order)

    # Enqueue async dispatch worker when food is READY (never inside the HTTP request)
    if new_status == OrderStatus.READY.value and order.rider_id is None:
        await enqueue_dispatch(order.id)
    elif new_status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value) and order.rider_id:
        await sweep_unassigned_ready_orders(db)

    rider_loc = None
    if order.rider_id:
        loc = await get_rider_live_location(db, order.rider_id)
        if loc:
            rider_loc = {"lat": loc["lat"], "lng": loc["lng"]}

    await tracking_broker.publish(
        order.id,
        {
            "event": "order_status_updated",
            "order_id": order.id,
            "status": order.status,
            "rider_id": order.rider_id,
            "rider_location": rider_loc,
            "eta_seconds": order.eta_seconds,
            "updated_at": now.isoformat(),
        },
    )

    return order
