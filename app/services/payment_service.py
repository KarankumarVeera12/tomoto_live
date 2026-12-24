"""Payment webhook verification and idempotent processing."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Order, OrderStatus, PaymentEvent, PaymentStatus, utc_now
from app.schemas import PaymentWebhookRequest, PaymentWebhookResponse
from app.security import BadRequestError, NotFoundError, verify_webhook_signature
from app.services.location_service import tracking_broker


async def process_payment_webhook(
    db: AsyncSession,
    raw_body: bytes,
    signature_header: str | None,
    payload: PaymentWebhookRequest,
) -> PaymentWebhookResponse:
    """Verify HMAC signature, deduplicate by event.id, and accept order on payment.succeeded."""
    verify_webhook_signature(raw_body=raw_body, signature_header=signature_header)

    existing_res = await db.execute(select(PaymentEvent).where(PaymentEvent.id == payload.id))
    existing_event = existing_res.scalar_one_or_none()
    if existing_event is not None:
        order_res = await db.execute(select(Order).where(Order.id == existing_event.order_id))
        existing_order = order_res.scalar_one_or_none()
        return PaymentWebhookResponse(
            received=True,
            event_id=existing_event.id,
            order_id=existing_event.order_id,
            order_status=existing_order.status if existing_order else "UNKNOWN",
            payment_status=existing_order.payment_status if existing_order else "UNKNOWN",
            idempotent_replay=True,
        )

    order_res = await db.execute(select(Order).where(Order.id == payload.data.order_id))
    order = order_res.scalar_one_or_none()
    if order is None:
        raise NotFoundError(f"Order '{payload.data.order_id}' not found", code="ORDER_NOT_FOUND")

    amount = float(payload.data.amount) if payload.data.amount is not None else order.total
    if amount < 0:
        raise BadRequestError("Payment amount cannot be negative", code="INVALID_PAYMENT_AMOUNT")

    now = utc_now()
    event_record = PaymentEvent(
        id=payload.id,
        event_type=payload.type,
        order_id=order.id,
        amount=amount,
        payload_json=payload.model_dump(),
        processed_at=now,
    )
    db.add(event_record)

    status_changed = False
    if payload.type == "payment.succeeded":
        order.payment_status = PaymentStatus.SUCCEEDED.value
        if order.status == OrderStatus.PLACED.value:
            order.status = OrderStatus.ACCEPTED.value
            order.accepted_at = now
            order.updated_at = now
            status_changed = True
    elif payload.type == "payment.failed":
        if order.payment_status != PaymentStatus.SUCCEEDED.value:
            order.payment_status = PaymentStatus.FAILED.value
            order.updated_at = now

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        order_res = await db.execute(select(Order).where(Order.id == payload.data.order_id))
        latest_order = order_res.scalar_one_or_none()
        return PaymentWebhookResponse(
            received=True,
            event_id=payload.id,
            order_id=payload.data.order_id,
            order_status=latest_order.status if latest_order else "UNKNOWN",
            payment_status=latest_order.payment_status if latest_order else "UNKNOWN",
            idempotent_replay=True,
        )

    await db.refresh(order)

    if status_changed:
        await tracking_broker.publish(
            order.id,
            {
                "event": "order_status_updated",
                "order_id": order.id,
                "status": order.status,
                "rider_id": order.rider_id,
                "rider_location": None,
                "eta_seconds": order.eta_seconds,
                "updated_at": now.isoformat(),
            },
        )

    return PaymentWebhookResponse(
        received=True,
        event_id=event_record.id,
        order_id=order.id,
        order_status=order.status,
        payment_status=order.payment_status,
        idempotent_replay=False,
    )
