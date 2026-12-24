"""Restaurant menu operations."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import CurrentActor
from app.models import MenuItem, Restaurant, UserRole
from app.schemas import MenuItemCreateRequest
from app.security import ForbiddenError, NotFoundError


async def create_menu_item(
    db: AsyncSession,
    actor: CurrentActor,
    restaurant_id: str,
    payload: MenuItemCreateRequest,
) -> MenuItem:
    restaurant_result = await db.execute(
        select(Restaurant).where(Restaurant.id == restaurant_id)
    )
    restaurant = restaurant_result.scalar_one_or_none()
    if restaurant is None:
        raise NotFoundError(f"Restaurant '{restaurant_id}' not found", code="RESTAURANT_NOT_FOUND")
    if actor.role != UserRole.ADMIN.value and actor.actor_id != restaurant.id:
        raise ForbiddenError("Restaurant does not own this menu", code="RESTAURANT_FORBIDDEN")

    menu_item = MenuItem(
        restaurant_id=restaurant.id,
        name=payload.name,
        description=payload.description,
        price=payload.price,
    )
    db.add(menu_item)
    await db.commit()
    await db.refresh(menu_item)
    return menu_item


async def list_menu_items(db: AsyncSession, restaurant_id: str) -> list[MenuItem]:
    restaurant_result = await db.execute(
        select(Restaurant.id).where(Restaurant.id == restaurant_id)
    )
    if restaurant_result.scalar_one_or_none() is None:
        raise NotFoundError(f"Restaurant '{restaurant_id}' not found", code="RESTAURANT_NOT_FOUND")

    result = await db.execute(
        select(MenuItem)
        .where(MenuItem.restaurant_id == restaurant_id, MenuItem.is_available.is_(True))
        .order_by(MenuItem.name, MenuItem.id)
    )
    return list(result.scalars().all())
