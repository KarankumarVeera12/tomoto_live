"""Signed payment provider webhook endpoint."""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_settings
from app.schemas import MockPaymentRequest, PaymentWebhookRequest, PaymentWebhookResponse
from app.security import BadRequestError, ForbiddenError
from app.services.payment_service import process_payment_webhook

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post(
    "/webhook",
    response_model=PaymentWebhookResponse,
    summary="Process signed payment provider webhook events idempotently",
)
async def payment_webhook_endpoint(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
) -> PaymentWebhookResponse:
    raw_body = await request.body()
    try:
        payload = PaymentWebhookRequest.model_validate_json(raw_body)
    except ValidationError as exc:
        raise BadRequestError(
            "Invalid webhook payload",
            code="INVALID_WEBHOOK_PAYLOAD",
            details=exc.errors(),
        ) from exc

    return await process_payment_webhook(
        db=db,
        raw_body=raw_body,
        signature_header=x_signature,
        payload=payload,
    )


@router.post(
    "/mock-success",
    response_model=PaymentWebhookResponse,
    summary="Simulate a signed successful payment in local evaluation mode only",
)
async def mock_payment_success_endpoint(
    request: MockPaymentRequest,
    db: AsyncSession = Depends(get_db),
) -> PaymentWebhookResponse:
    settings = get_settings()
    if settings.APP_ENV != "development" or not settings.ENABLE_EVAL_HOOKS:
        raise ForbiddenError("Mock payments are available only in local evaluation mode", code="MOCK_PAYMENT_DISABLED")

    payload = PaymentWebhookRequest(
        id=f"evt_local_{uuid.uuid4()}",
        type="payment.succeeded",
        data={"order_id": request.order_id},
    )
    raw_body = payload.model_dump_json().encode("utf-8")
    timestamp = int(time.time())
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    signature = hmac.new(
        settings.PAYMENT_WEBHOOK_SECRET.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    return await process_payment_webhook(
        db=db,
        raw_body=raw_body,
        signature_header=f"t={timestamp},v1={signature}",
        payload=payload,
    )
