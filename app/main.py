"""FastAPI application entrypoint, auth endpoints, consistent error handling, and lifecycle."""

from __future__ import annotations

import hmac
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.database import close_redis, get_db, get_settings, init_db
from app.dependencies import CurrentActor, get_current_user
from app.models import Restaurant, Rider, User, UserRole, utc_now
from app.routers import evaluation, menu, orders, payments, riders, support, tracking
from app.schemas import (
    AdminBootstrapRequest,
    AuthResponse,
    ErrorDetail,
    ErrorResponse,
    LoginRequest,
    RegisterRequest,
)
from app.security import (
    AppException,
    ConflictError,
    ForbiddenError,
    UnauthorizedError,
    create_access_token,
    hash_password,
    verify_password,
)
from app.services.dispatch_service import ensure_local_worker_running, stop_local_worker


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db()
    await ensure_local_worker_running()
    try:
        yield
    finally:
        await stop_local_worker()
        await close_redis()


settings = get_settings()
app = FastAPI(
    title=settings.APP_NAME,
    description="High-throughput order dispatch and live tracking backend.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)


def _error_response(status_code: int, code: str, message: str, details=None) -> JSONResponse:
    body = ErrorResponse(
        error=ErrorDetail(
            code=code,
            message=message,
            details=details if details is not None else {},
        )
    )
    return JSONResponse(status_code=status_code, content=jsonable_encoder(body.model_dump()))


@app.exception_handler(AppException)
async def app_exception_handler(_request: Request, exc: AppException) -> JSONResponse:
    return _error_response(exc.status_code, exc.code, exc.message, exc.details)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return _error_response(
        422,
        "VALIDATION_ERROR",
        "Request validation failed",
        exc.errors(),
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return _error_response(
        exc.status_code,
        f"HTTP_{exc.status_code}",
        str(exc.detail),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
    return _error_response(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "INTERNAL_SERVER_ERROR",
        "An unexpected internal error occurred",
    )


@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, str]:
    return {"status": "ok", "service": settings.APP_NAME}


@app.post("/api/auth/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED, tags=["Auth"])
async def register(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthResponse:
    if payload.role == UserRole.ADMIN:
        raise ForbiddenError(
            "Admin accounts must be created through the protected bootstrap endpoint",
            code="ADMIN_BOOTSTRAP_REQUIRED",
        )

    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("Email is already registered", code="EMAIL_EXISTS")

    now = utc_now()
    user_id = str(uuid.uuid4())
    user = User(
        id=user_id,
        email=payload.email,
        password_hash=hash_password(payload.password),
        role=payload.role.value,
        name=payload.name or payload.email.split("@")[0],
        created_at=now,
    )
    db.add(user)

    actor_id = user_id
    if payload.role == UserRole.RESTAURANT:
        actor_id = str(uuid.uuid4())
        db.add(
            Restaurant(
                id=actor_id,
                owner_user_id=user_id,
                name=user.name,
                lat=payload.lat if payload.lat is not None else 12.9716,
                lng=payload.lng if payload.lng is not None else 77.5946,
                is_open=True,
                created_at=now,
            )
        )
    elif payload.role == UserRole.RIDER:
        actor_id = str(uuid.uuid4())
        db.add(
            Rider(
                id=actor_id,
                user_id=user_id,
                name=user.name,
                capacity=payload.capacity,
                active_orders_count=0,
                is_online=False,
                created_at=now,
            )
        )

    await db.commit()
    token = create_access_token(user_id=user_id, role=user.role, actor_id=actor_id)
    return AuthResponse(access_token=token, user_id=user_id, role=user.role, actor_id=actor_id)


@app.post(
    "/api/auth/bootstrap-admin",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["Auth"],
    summary="Create the first admin account using the configured bootstrap key",
)
async def bootstrap_admin(
    payload: AdminBootstrapRequest,
    bootstrap_key: str | None = Header(default=None, alias="X-Admin-Bootstrap-Key"),
    db: AsyncSession = Depends(get_db),
) -> AuthResponse:
    configured_key = get_settings().ADMIN_BOOTSTRAP_KEY
    if not configured_key:
        raise ForbiddenError(
            "Admin bootstrap is disabled until ADMIN_BOOTSTRAP_KEY is configured",
            code="ADMIN_BOOTSTRAP_DISABLED",
        )
    if not bootstrap_key or not hmac.compare_digest(bootstrap_key, configured_key):
        raise UnauthorizedError("Invalid admin bootstrap key", code="INVALID_BOOTSTRAP_KEY")

    admin_result = await db.execute(
        select(User.id).where(User.role == UserRole.ADMIN.value).limit(1)
    )
    if admin_result.scalar_one_or_none() is not None:
        raise ConflictError("An admin account has already been bootstrapped", code="ADMIN_ALREADY_BOOTSTRAPPED")

    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError("Email is already registered", code="EMAIL_EXISTS")

    now = utc_now()
    user_id = str(uuid.uuid4())
    user = User(
        id=user_id,
        email=payload.email,
        password_hash=hash_password(payload.password),
        role=UserRole.ADMIN.value,
        name=payload.name,
        created_at=now,
    )
    db.add(user)
    await db.commit()
    token = create_access_token(user_id=user_id, role=user.role, actor_id=user_id)
    return AuthResponse(access_token=token, user_id=user_id, role=user.role, actor_id=user_id)


@app.post("/api/auth/login", response_model=AuthResponse, tags=["Auth"])
async def login(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthResponse:
    res = await db.execute(select(User).where(User.email == payload.email))
    user = res.scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise UnauthorizedError("Invalid email or password", code="INVALID_CREDENTIALS")

    actor_id = user.id
    if user.role == UserRole.RESTAURANT.value:
        rest_res = await db.execute(select(Restaurant).where(Restaurant.owner_user_id == user.id))
        rest = rest_res.scalar_one_or_none()
        if rest:
            actor_id = rest.id
    elif user.role == UserRole.RIDER.value:
        rider_res = await db.execute(select(Rider).where(Rider.user_id == user.id))
        rider = rider_res.scalar_one_or_none()
        if rider:
            actor_id = rider.id

    token = create_access_token(user_id=user.id, role=user.role, actor_id=actor_id)
    return AuthResponse(access_token=token, user_id=user.id, role=user.role, actor_id=actor_id)


@app.get("/api/auth/me", tags=["Auth"])
async def get_me(actor: CurrentActor = Depends(get_current_user)) -> dict[str, str]:
    return {"user_id": actor.user_id, "role": actor.role, "actor_id": actor.actor_id}


app.include_router(orders.router)
app.include_router(menu.router)
app.include_router(riders.router)
app.include_router(payments.router)
app.include_router(tracking.router)
app.include_router(support.router)
app.include_router(evaluation.router)

STATIC_DIR = Path(__file__).resolve().parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def serve_frontend() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.middleware("http")
async def add_static_no_cache_header(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response
