"""Database configuration, settings, and Redis connection management."""

from __future__ import annotations

from functools import lru_cache
from typing import AsyncGenerator

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Tomato Live"
    APP_ENV: str = "development"
    DEBUG: bool = False

    DATABASE_URL: str = "sqlite+aiosqlite:///./tomato_live.db"

    REDIS_URL: str = "redis://localhost:6379/0"
    USE_FAKE_REDIS: bool = True

    DISPATCH_BACKEND: str = "local"  # "local" or "celery"
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    JWT_SECRET: str = Field(min_length=32)
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440
    ADMIN_BOOTSTRAP_KEY: str = ""

    PAYMENT_WEBHOOK_SECRET: str = Field(min_length=32)
    WEBHOOK_TOLERANCE_SECONDS: int = 300

    ENABLE_EVAL_HOOKS: bool = False

    RIDER_OFFLINE_SECONDS: int = 60
    OFFER_TIMEOUT_SECONDS: int = 30
    DISPATCH_RADIUS_KM: float = 5.0
    DISPATCH_MAX_RADIUS_KM: float = 20.0
    AVERAGE_RIDER_SPEED_MPS: float = 8.33
    ROAD_DISTANCE_MULTIPLIER: float = 1.3

    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()


class Base(DeclarativeBase):
    """SQLAlchemy declarative base class."""


def _create_engine(database_url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine configured for SQLite or PostgreSQL."""
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    is_sqlite = database_url.startswith("sqlite")
    kwargs: dict = {"echo": False, "future": True}
    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_size"] = 20
        kwargs["max_overflow"] = 30
        kwargs["pool_pre_ping"] = True

    eng = create_async_engine(database_url, **kwargs)

    if is_sqlite:
        @event.listens_for(eng.sync_engine, "connect")
        def _set_sqlite_pragma(dbapi_conn, _connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.close()

    return eng


settings = get_settings()
engine: AsyncEngine = _create_engine(settings.DATABASE_URL)
async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


_redis_client = None


async def get_redis():
    """Return a shared async Redis (or FakeRedis) client."""
    global _redis_client
    if _redis_client is not None:
        return _redis_client

    current = get_settings()
    if current.USE_FAKE_REDIS:
        import fakeredis.aioredis

        _redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    else:
        import redis.asyncio as aioredis

        _redis_client = aioredis.from_url(
            current.REDIS_URL,
            decode_responses=True,
            max_connections=100,
        )
    return _redis_client


async def close_redis() -> None:
    """Close the shared Redis client."""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


async def init_db() -> None:
    """Create database tables if they do not exist."""
    from app import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session per request."""
    async with async_session_factory() as session:
        try:
            yield session
        finally:
            await session.close()
