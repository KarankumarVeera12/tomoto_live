"""Pydantic request and response schemas for Tomato Live."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models import OrderStatus, UserRole


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorDetail


class LatLng(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=4, max_length=128)
    role: UserRole
    name: str = Field(default="", max_length=255)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    capacity: int = Field(default=2, ge=1, le=20)


class LoginRequest(BaseModel):
    email: str
    password: str


class AdminBootstrapRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=4, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    role: str
    actor_id: str


class MenuItemCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    price: float = Field(..., gt=0)


class MenuItemResponse(BaseModel):
    id: str
    restaurant_id: str
    name: str
    description: str | None
    price: float
    is_available: bool


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=1, ge=0, le=500)
    restaurants: int = Field(default=1, ge=0, le=500)
    customers: int = Field(default=1, ge=0, le=500)
    near: LatLng
    rider_capacity: int = Field(default=2, ge=1, le=50)


class EvalRiderOut(BaseModel):
    id: str
    token: str
    capacity: int


class EvalActorOut(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRiderOut]
    restaurants: list[EvalActorOut]
    customers: list[EvalActorOut]


class OrderItemIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = "Item"
    quantity: int = Field(default=1, ge=1)
    price: float = Field(default=0.0, ge=0.0)
    menu_item_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            if "qty" in normalized and "quantity" not in normalized:
                normalized["quantity"] = normalized.pop("qty")
            if "unit_price" in normalized and "price" not in normalized:
                normalized["price"] = normalized.pop("unit_price")
            if "title" in normalized and "name" not in normalized:
                normalized["name"] = normalized.pop("title")
            return normalized
        return data


class OrderCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    restaurant_id: str = Field(..., min_length=1)
    items: list[OrderItemIn] = Field(default_factory=list)
    total: float | None = Field(default=None, gt=0)
    delivery_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    delivery_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    dropoff: LatLng | None = None
    destination: LatLng | None = None
    promised_eta_seconds: int = Field(default=1800, gt=0, le=14400)

    @model_validator(mode="before")
    @classmethod
    def normalize_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            if "amount" in normalized and "total" not in normalized:
                normalized["total"] = normalized.pop("amount")
            return normalized
        return data

    @model_validator(mode="after")
    def resolve_total_and_coords(self) -> "OrderCreateRequest":
        if self.dropoff is not None:
            self.delivery_lat = self.dropoff.lat
            self.delivery_lng = self.dropoff.lng
        elif self.destination is not None:
            self.delivery_lat = self.destination.lat
            self.delivery_lng = self.destination.lng

        if self.total is None:
            computed = round(sum(item.price * item.quantity for item in self.items), 2)
            if computed <= 0:
                raise ValueError("Either 'total' (> 0) or priced 'items' must be provided")
            self.total = computed
        else:
            self.total = round(self.total, 2)
        return self


class OrderStatusUpdateRequest(BaseModel):
    status: OrderStatus


class OrderResponse(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    rider_id: str | None = None
    status: str
    payment_status: str
    items: list[dict[str, Any]]
    total: float
    pickup_lat: float
    pickup_lng: float
    delivery_lat: float
    delivery_lng: float
    eta_seconds: int | None = None
    delay_reason: str | None = None
    placed_at: datetime
    accepted_at: datetime | None = None
    ready_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None
    updated_at: datetime


class RiderLocationUpdateRequest(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    speed_mps: float | None = Field(default=None, ge=0.0, le=60.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)


class RiderLocationResponse(BaseModel):
    rider_id: str
    lat: float
    lng: float
    is_online: bool
    last_seen_at: datetime


class RiderCreateRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=4, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    capacity: int = Field(default=2, ge=1, le=20)


class RiderOfferOut(BaseModel):
    offer_id: str
    order_id: str
    status: str
    distance_km: float
    expires_at: datetime


class RiderOffersResponse(BaseModel):
    offers: list[RiderOfferOut]


class AcceptOfferResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
    eta_seconds: int | None = None


class PaymentWebhookData(BaseModel):
    order_id: str = Field(..., min_length=1)
    amount: float | None = Field(default=None, ge=0.0)


class PaymentWebhookRequest(BaseModel):
    id: str = Field(..., min_length=1)
    type: str = Field(..., min_length=1)
    data: PaymentWebhookData


class MockPaymentRequest(BaseModel):
    order_id: str = Field(..., min_length=1)


class PaymentWebhookResponse(BaseModel):
    received: bool = True
    event_id: str
    order_id: str
    order_status: str
    payment_status: str
    idempotent_replay: bool = False


class SupportAskRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    question: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="before")
    @classmethod
    def normalize_question(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            if "question" not in normalized:
                if "query" in normalized:
                    normalized["question"] = normalized.pop("query")
                elif "message" in normalized:
                    normalized["question"] = normalized.pop("message")
            return normalized
        return data


class ToolCallTrace(BaseModel):
    tool: str
    arguments: dict[str, Any]
    result: dict[str, Any]


class SupportAskResponse(BaseModel):
    order_id: str
    question: str
    answer: str
    status: str
    delay_reason: str
    eta_seconds: int | None = None
    tool_calls: list[ToolCallTrace]
