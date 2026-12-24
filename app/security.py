"""Authentication, JWT tokens, password hashing, HMAC webhook verification, and standard exceptions."""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import bcrypt
import jwt
from pydantic import BaseModel

from app.database import get_settings


class AppException(Exception):
    """Base application exception rendered into the consistent API error format."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Any = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details if details is not None else {}
        super().__init__(message)


class BadRequestError(AppException):
    def __init__(self, message: str, code: str = "BAD_REQUEST", details: Any = None) -> None:
        super().__init__(400, code, message, details)


class UnauthorizedError(AppException):
    def __init__(self, message: str = "Authentication required", code: str = "UNAUTHORIZED", details: Any = None) -> None:
        super().__init__(401, code, message, details)


class PaymentRequiredError(AppException):
    def __init__(self, message: str = "Payment required", code: str = "PAYMENT_REQUIRED", details: Any = None) -> None:
        super().__init__(402, code, message, details)


class ForbiddenError(AppException):
    def __init__(self, message: str = "Insufficient permissions", code: str = "FORBIDDEN", details: Any = None) -> None:
        super().__init__(403, code, message, details)


class NotFoundError(AppException):
    def __init__(self, message: str = "Resource not found", code: str = "NOT_FOUND", details: Any = None) -> None:
        super().__init__(404, code, message, details)


class ConflictError(AppException):
    def __init__(self, message: str, code: str = "CONFLICT", details: Any = None) -> None:
        super().__init__(409, code, message, details)


class TokenPayload(BaseModel):
    sub: str
    role: str
    actor_id: str | None = None
    exp: int


def hash_password(password: str) -> str:
    """Hash a plaintext password using bcrypt."""
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a bcrypt hash."""
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def create_access_token(
    user_id: str,
    role: str,
    actor_id: str | None = None,
    expires_minutes: int | None = None,
) -> str:
    """Create a signed HS256 JWT token."""
    settings = get_settings()
    expire_delta = timedelta(minutes=expires_minutes or settings.JWT_EXPIRE_MINUTES)
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": user_id,
        "role": role,
        "actor_id": actor_id or user_id,
        "iat": int(now.timestamp()),
        "exp": int((now + expire_delta).timestamp()),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> TokenPayload:
    """Decode and validate an HS256 JWT token."""
    settings = get_settings()
    try:
        decoded = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM],
        )
        return TokenPayload(**decoded)
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("Token has expired", code="TOKEN_EXPIRED") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("Invalid authentication token", code="INVALID_TOKEN") from exc


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str | None = None,
    tolerance_seconds: int | None = None,
) -> int:
    """Verify HMAC-SHA256 webhook signature: X-Signature: t=<unix>,v1=<hex>."""
    if not signature_header:
        raise UnauthorizedError("Missing X-Signature header", code="MISSING_SIGNATURE")

    settings = get_settings()
    webhook_secret = secret or settings.PAYMENT_WEBHOOK_SECRET
    tolerance = settings.WEBHOOK_TOLERANCE_SECONDS if tolerance_seconds is None else tolerance_seconds

    parts: dict[str, str] = {}
    for segment in signature_header.split(","):
        segment = segment.strip()
        if "=" not in segment:
            continue
        k, v = segment.split("=", 1)
        parts[k.strip()] = v.strip()

    ts_str = parts.get("t")
    v1_sig = parts.get("v1")
    if not ts_str or not v1_sig:
        raise UnauthorizedError("Malformed X-Signature header", code="INVALID_SIGNATURE_FORMAT")

    try:
        timestamp = int(ts_str)
    except ValueError as exc:
        raise UnauthorizedError("Invalid signature timestamp", code="INVALID_SIGNATURE_TIMESTAMP") from exc

    if tolerance > 0:
        now = int(time.time())
        if abs(now - timestamp) > tolerance:
            raise UnauthorizedError("Webhook signature timestamp outside tolerance", code="SIGNATURE_EXPIRED")

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(v1_sig.lower(), expected_sig.lower()):
        raise UnauthorizedError("Invalid webhook signature", code="INVALID_SIGNATURE")

    return timestamp
