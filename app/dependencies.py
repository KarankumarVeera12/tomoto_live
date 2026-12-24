"""FastAPI authentication and role-based authorization dependencies."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Query, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import User, UserRole
from app.security import ForbiddenError, UnauthorizedError, decode_access_token

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentActor:
    """Authenticated actor resolved from JWT and database."""

    user_id: str
    role: str
    actor_id: str


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> CurrentActor:
    """Validate Bearer JWT (or ?token= query param for SSE) and return current actor."""
    raw_token = credentials.credentials if credentials else token
    if not raw_token:
        raise UnauthorizedError("Missing authentication token", code="MISSING_TOKEN")

    payload = decode_access_token(raw_token)
    result = await db.execute(select(User).where(User.id == payload.sub))
    user = result.scalar_one_or_none()
    if user is None:
        raise UnauthorizedError("Authenticated user no longer exists", code="USER_NOT_FOUND")

    return CurrentActor(
        user_id=user.id,
        role=user.role,
        actor_id=payload.actor_id or user.id,
    )


def require_roles(*allowed_roles: UserRole):
    """Dependency factory enforcing role-based access control."""
    allowed_values = {r.value for r in allowed_roles}

    async def _role_checker(
        actor: CurrentActor = Depends(get_current_user),
    ) -> CurrentActor:
        if actor.role not in allowed_values:
            raise ForbiddenError(
                f"Role '{actor.role}' is not allowed to perform this action",
                code="FORBIDDEN_ROLE",
                details={"required_roles": sorted(allowed_values), "actual_role": actor.role},
            )
        return actor

    return _role_checker
