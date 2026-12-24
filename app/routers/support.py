"""AI Support endpoint grounded via tool calls + Ops delay reason classification."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_settings
from app.dependencies import CurrentActor, get_current_user, require_roles
from app.models import DispatchOffer, OfferStatus, Order, OrderStatus, PaymentStatus, UserRole, utc_now
from app.schemas import SupportAskRequest, SupportAskResponse, ToolCallTrace
from app.services.location_service import _as_utc, get_rider_live_location
from app.services.order_service import get_order_authorized

router = APIRouter(prefix="/api/support", tags=["AI Support"])


async def _tool_get_order_status(db: AsyncSession, order: Order) -> dict[str, Any]:
    now = utc_now()
    placed_at = _as_utc(order.placed_at) or now
    elapsed_seconds = max(0, int((now - placed_at).total_seconds()))
    return {
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "rider_id": order.rider_id,
        "eta_seconds": order.eta_seconds,
        "promised_eta_seconds": order.promised_eta_seconds,
        "elapsed_seconds": elapsed_seconds,
        "placed_at": order.placed_at.isoformat() if order.placed_at else None,
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
    }


async def _tool_get_rider_location_and_eta(db: AsyncSession, order: Order) -> dict[str, Any]:
    if not order.rider_id:
        return {
            "assigned": False,
            "rider_id": None,
            "is_online": False,
            "location": None,
            "eta_seconds": order.eta_seconds,
        }

    live = await get_rider_live_location(db, order.rider_id)
    if live is None:
        return {
            "assigned": True,
            "rider_id": order.rider_id,
            "is_online": False,
            "location": None,
            "eta_seconds": order.eta_seconds,
        }

    return {
        "assigned": True,
        "rider_id": order.rider_id,
        "is_online": True,
        "location": {"lat": live["lat"], "lng": live["lng"]},
        "eta_seconds": order.eta_seconds,
    }


async def _tool_get_dispatch_history(db: AsyncSession, order: Order) -> dict[str, Any]:
    res = await db.execute(select(DispatchOffer).where(DispatchOffer.order_id == order.id))
    offers = list(res.scalars().all())
    counts = Counter(o.status for o in offers)
    return {
        "total_offers": len(offers),
        "pending_offers": counts.get(OfferStatus.PENDING.value, 0),
        "expired_offers": counts.get(OfferStatus.EXPIRED.value, 0),
        "rejected_offers": counts.get(OfferStatus.REJECTED.value, 0),
        "accepted_offers": counts.get(OfferStatus.ACCEPTED.value, 0),
    }


def _classify_delay(
    order: Order,
    order_info: dict[str, Any],
    rider_info: dict[str, Any],
    dispatch_info: dict[str, Any],
) -> dict[str, Any]:
    now = utc_now()
    status = order.status
    elapsed = order_info["elapsed_seconds"]
    promised = order.promised_eta_seconds

    if status == OrderStatus.CANCELLED.value:
        return {"delay_reason": "CANCELLED", "is_late": False, "explanation": "Order was cancelled."}
    if status == OrderStatus.DELIVERED.value:
        return {"delay_reason": "ON_TIME", "is_late": False, "explanation": "Order has been delivered."}

    if status == OrderStatus.PLACED.value and order.payment_status != PaymentStatus.SUCCEEDED.value:
        return {
            "delay_reason": "PAYMENT_PENDING",
            "is_late": elapsed > 120,
            "explanation": "Waiting for payment confirmation before the restaurant can accept.",
        }

    if status == OrderStatus.ACCEPTED.value:
        accepted_at = _as_utc(order.accepted_at) or now
        prep_seconds = int((now - accepted_at).total_seconds())
        is_late = prep_seconds > 900 or elapsed > promised
        return {
            "delay_reason": "RESTAURANT_PREP_DELAY" if is_late else "ON_TIME",
            "is_late": is_late,
            "explanation": (
                f"Restaurant has been preparing the order for {prep_seconds // 60} min."
                if is_late
                else "Restaurant is preparing the order within expected time."
            ),
        }

    if status == OrderStatus.READY.value and not order.rider_id:
        expired = dispatch_info["expired_offers"]
        if dispatch_info["total_offers"] == 0:
            return {
                "delay_reason": "NO_RIDER_AVAILABLE",
                "is_late": True,
                "explanation": "Food is ready, waiting for an available nearby rider.",
            }
        return {
            "delay_reason": "DISPATCH_DELAY",
            "is_late": expired > 0 or elapsed > promised,
            "explanation": (
                f"Food is ready; dispatch is matching a rider ({expired} previous offer(s) timed out)."
            ),
        }

    if status == OrderStatus.READY.value and order.rider_id:
        if not rider_info["is_online"]:
            return {
                "delay_reason": "RIDER_OFFLINE_OR_STALLED",
                "is_late": True,
                "explanation": "Assigned rider has not sent a live location ping recently.",
            }
        ready_at = _as_utc(order.ready_at) or now
        wait_seconds = int((now - ready_at).total_seconds())
        is_late = wait_seconds > 600 or elapsed > promised
        return {
            "delay_reason": "RIDER_EN_ROUTE_TO_PICKUP" if is_late else "ON_TIME",
            "is_late": is_late,
            "explanation": "Assigned rider is on the way to the restaurant for pickup.",
        }

    if status == OrderStatus.PICKED_UP.value:
        if not rider_info["is_online"]:
            return {
                "delay_reason": "RIDER_OFFLINE_OR_STALLED",
                "is_late": True,
                "explanation": "Rider picked up the order, but live GPS signal is currently silent.",
            }
        eta = order.eta_seconds or 0
        is_late = (elapsed + eta) > promised
        return {
            "delay_reason": "TRAFFIC_OR_TRANSIT_DELAY" if is_late else "ON_TIME",
            "is_late": is_late,
            "explanation": (
                "Rider is in transit and experiencing slower road progress than promised."
                if is_late
                else "Rider is in transit to your delivery location."
            ),
        }

    return {"delay_reason": "ON_TIME", "is_late": False, "explanation": "Order is progressing normally."}


def _synthesize_grounded_answer(
    question: str,
    order_info: dict[str, Any],
    rider_info: dict[str, Any],
    dispatch_info: dict[str, Any],
    delay_info: dict[str, Any],
) -> str:
    status = order_info["status"]
    eta = order_info["eta_seconds"]
    eta_text = f" Estimated arrival in ~{max(1, eta // 60)} min ({eta}s)." if eta else ""
    rider_text = ""
    if rider_info["assigned"]:
        if rider_info["location"]:
            loc = rider_info["location"]
            rider_text = f" Assigned rider {rider_info['rider_id']} is online at ({loc['lat']:.5f}, {loc['lng']:.5f})."
        else:
            rider_text = f" Assigned rider {rider_info['rider_id']} currently has no recent live GPS ping."

    q_lower = question.lower()
    if "late" in q_lower or "delay" in q_lower or "why" in q_lower:
        return (
            f"Order {order_info['order_id']} is currently {status}. "
            f"Delay classification: {delay_info['delay_reason']}. "
            f"{delay_info['explanation']}{rider_text}{eta_text}"
        )

    return (
        f"Order {order_info['order_id']} is currently {status} "
        f"(payment: {order_info['payment_status']}).{rider_text}{eta_text} "
        f"Status detail: {delay_info['explanation']} (ops reason: {delay_info['delay_reason']})."
    )


async def _run_openai_tool_loop(
    question: str,
    order: Order,
    tool_executors: dict[str, Any],
) -> tuple[str | None, list[ToolCallTrace]]:
    """Run real OpenAI function-calling loop over verified order tools when OPENAI_API_KEY is set."""
    settings = get_settings()
    if not settings.OPENAI_API_KEY:
        return None, []
    try:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
        tool_defs = [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Fetch real-time {name} data for order {order.id}.",
                    "parameters": {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}},
                        "required": ["order_id"],
                    },
                },
            }
            for name in tool_executors
        ]
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are Tomato Live customer support. Always call the provided tools "
                    "to inspect order status, rider location, dispatch history, and delay classification. "
                    "Never invent any status, location, or ETA."
                ),
            },
            {"role": "user", "content": f"Order ID: {order.id}\nQuestion: {question}"},
        ]
        traces: list[ToolCallTrace] = []
        for _ in range(5):
            resp = await client.chat.completions.create(
                model=settings.OPENAI_MODEL,
                temperature=0.0,
                messages=messages,
                tools=tool_defs,
                tool_choice="auto",
            )
            msg = resp.choices[0].message
            if not msg.tool_calls:
                return (msg.content.strip() if msg.content else None), traces

            messages.append(msg.model_dump(exclude_none=True))
            for tc in msg.tool_calls:
                fn_name = tc.function.name
                executor = tool_executors.get(fn_name)
                result = await executor() if executor else {"error": "Unknown tool"}
                traces.append(
                    ToolCallTrace(
                        tool=fn_name,
                        arguments={"order_id": order.id},
                        result=result,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(result),
                    }
                )
        return None, traces
    except Exception:
        return None, []


@router.post(
    "/ask",
    response_model=SupportAskResponse,
    summary="Answer customer order questions strictly from real order tool calls and classify delays",
)
async def ask_support_endpoint(
    payload: SupportAskRequest,
    actor: CurrentActor = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SupportAskResponse:
    order = await get_order_authorized(db=db, actor=actor, order_id=payload.order_id)

    async def _exec_order_status() -> dict[str, Any]:
        return await _tool_get_order_status(db, order)

    async def _exec_rider_eta() -> dict[str, Any]:
        return await _tool_get_rider_location_and_eta(db, order)

    async def _exec_dispatch() -> dict[str, Any]:
        return await _tool_get_dispatch_history(db, order)

    async def _exec_delay() -> dict[str, Any]:
        oi = await _tool_get_order_status(db, order)
        ri = await _tool_get_rider_location_and_eta(db, order)
        di = await _tool_get_dispatch_history(db, order)
        return _classify_delay(order, oi, ri, di)

    order_info = await _exec_order_status()
    rider_info = await _exec_rider_eta()
    dispatch_info = await _exec_dispatch()
    delay_info = _classify_delay(order, order_info, rider_info, dispatch_info)

    # Persist latest ops delay classification on the order
    order.delay_reason = delay_info["delay_reason"]
    await db.commit()

    llm_answer, llm_traces = await _run_openai_tool_loop(
        payload.question,
        order,
        {
            "get_order_status": _exec_order_status,
            "get_rider_location_and_eta": _exec_rider_eta,
            "get_dispatch_history": _exec_dispatch,
            "classify_delay_reason": _exec_delay,
        },
    )
    tool_calls = llm_traces or [
        ToolCallTrace(tool="get_order_status", arguments={"order_id": order.id}, result=order_info),
        ToolCallTrace(tool="get_rider_location_and_eta", arguments={"order_id": order.id}, result=rider_info),
        ToolCallTrace(tool="get_dispatch_history", arguments={"order_id": order.id}, result=dispatch_info),
        ToolCallTrace(tool="classify_delay_reason", arguments={"order_id": order.id}, result=delay_info),
    ]
    answer = llm_answer or _synthesize_grounded_answer(
        payload.question,
        order_info,
        rider_info,
        dispatch_info,
        delay_info,
    )

    return SupportAskResponse(
        order_id=order.id,
        question=payload.question,
        answer=answer,
        status=order.status,
        delay_reason=delay_info["delay_reason"],
        eta_seconds=order.eta_seconds,
        tool_calls=tool_calls,
    )


@router.get(
    "/ops/delays",
    summary="Ops summary of order delay classifications",
)
async def ops_delay_summary_endpoint(
    actor: CurrentActor = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    res = await db.execute(select(Order))
    orders = list(res.scalars().all())
    breakdown: Counter[str] = Counter()
    items: list[dict[str, Any]] = []

    for order in orders:
        order_info = await _tool_get_order_status(db, order)
        rider_info = await _tool_get_rider_location_and_eta(db, order)
        dispatch_info = await _tool_get_dispatch_history(db, order)
        delay_info = _classify_delay(order, order_info, rider_info, dispatch_info)
        reason = delay_info["delay_reason"]
        breakdown[reason] += 1
        if delay_info["is_late"]:
            items.append(
                {
                    "order_id": order.id,
                    "status": order.status,
                    "delay_reason": reason,
                    "explanation": delay_info["explanation"],
                }
            )

    return {"breakdown": dict(breakdown), "delayed_orders": items}
