"""Pytest fixtures and test helpers for Tomato Live."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# Configure isolated test environment before importing app modules
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_tomato_live.db"
os.environ["APP_ENV"] = "development"
os.environ["USE_FAKE_REDIS"] = "true"
os.environ["DISPATCH_BACKEND"] = "local"
os.environ["ENABLE_EVAL_HOOKS"] = "true"
TEST_WEBHOOK_SECRET = "test_only_payment_webhook_secret_2026_not_for_deployment"
os.environ["JWT_SECRET"] = "test_only_jwt_signing_secret_2026_not_for_deployment"
os.environ["PAYMENT_WEBHOOK_SECRET"] = TEST_WEBHOOK_SECRET
os.environ["ADMIN_BOOTSTRAP_KEY"] = "test-admin-bootstrap-key"

from app.database import Base, close_redis, engine, get_redis, get_settings, init_db
from app.main import app
from app.services.dispatch_service import ensure_local_worker_running, stop_local_worker


def sign_webhook_payload(payload: dict, secret: str = TEST_WEBHOOK_SECRET, ts: int | None = None) -> tuple[bytes, str]:
    """Serialize payload and generate X-Signature header matching Stripe-style HMAC-SHA256."""
    timestamp = ts if ts is not None else int(time.time())
    raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signed = f"{timestamp}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return raw_body, f"t={timestamp},v1={sig}"


@pytest_asyncio.fixture
async def client() -> AsyncGenerator[AsyncClient, None]:
    """Reset SQLite DB and FakeRedis for each test, start local worker, and yield AsyncClient."""
    get_settings.cache_clear()
    await stop_local_worker()
    await close_redis()
    await engine.dispose()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    redis = await get_redis()
    await redis.flushall()
    await ensure_local_worker_running()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await stop_local_worker()
    await close_redis()
    await engine.dispose()
