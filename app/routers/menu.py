"""Restaurant menu management and browsing endpoints."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import CurrentActor, require_roles
from app.models import UserRole
from app.schemas import MenuItemCreateRequest, MenuItemResponse
from app.services.menu_service import create_menu_item, list_menu_items

router = APIRouter(prefix="/api/restaurants", tags=["Menu"])


@router.post(
    "/{restaurant_id}/menu",
    response_model=MenuItemResponse,
    status_code=201,
    summary="Add a food item to a restaurant menu",
)
async def create_menu_item_endpoint(
    restaurant_id: str,
    payload: MenuItemCreateRequest,
    actor: CurrentActor = Depends(require_roles(UserRole.RESTAURANT, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> MenuItemResponse:
    item = await create_menu_item(db, actor, restaurant_id, payload)
    return MenuItemResponse(
        id=item.id,
        restaurant_id=item.restaurant_id,
        name=item.name,
        description=item.description,
        price=item.price,
        is_available=item.is_available,
    )


@router.get(
    "/{restaurant_id}/menu",
    response_model=list[MenuItemResponse],
    summary="List available food items for a restaurant",
)
async def list_menu_items_endpoint(
    restaurant_id: str,
    db: AsyncSession = Depends(get_db),
) -> list[MenuItemResponse]:
    items = await list_menu_items(db, restaurant_id)
    return [
        MenuItemResponse(
            id=item.id,
            restaurant_id=item.restaurant_id,
            name=item.name,
            description=item.description,
            price=item.price,
            is_available=item.is_available,
        )
        for item in items
    ]
