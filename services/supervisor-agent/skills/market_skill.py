#!/usr/bin/env python3
"""Observed market data; missing prices and unavailable contracts stay explicit."""

import json
import math
from datetime import UTC, date, datetime
from typing import Any

from mcp_client import MCPClient


class MarketSkill:
    def __init__(self, mcp_client: MCPClient):
        self.mcp = mcp_client
        self.server = "market"

    async def execute(
        self,
        intent: str,
        query: str = "",
        field_id: str | None = None,
        user_id: str = "",
        tenant_id: str = "",
        context: dict[str, Any] = None,
        objectives: list[str] = None,
    ) -> dict[str, Any]:
        if intent == "create_contract":
            # The owner explicitly returns 501. Do not claim a write succeeded,
            # invent harvest/yield/prices, or issue a write before governance.
            return _unavailable("forward_contract_not_implemented")
        tools = {"price_current": "get_market_price", "price_forecast": "get_price_trend"}
        if intent not in tools:
            return {"type": "error", "response": f"نوعية استعلام السوق غير معروفة: {intent}"}
        context = context or {}
        # Context is caller-supplied JSON: only plain strings reach the market tool.
        crop = _text(context.get("crop"))
        if not crop:
            return _unavailable("crop_required")
        market = _text(context.get("market"))
        if not market:
            return _unavailable("market_required")
        arguments = {"crop": crop, "market": market}
        envelope = await self.mcp.call_tool(self.server, tools[intent], arguments)
        historical = intent == "price_forecast"
        try:
            if not isinstance(envelope, dict) or envelope.get("isError"):
                raise ValueError("tool error")
            data = json.loads(envelope["content"][0]["text"])
            if not isinstance(data, dict) or data.get("error"):
                raise ValueError("invalid market data")
            for name, expected in {**arguments, "tenant_id": tenant_id}.items():
                if data.get(name, expected) != expected:
                    raise ValueError("unexpected scope")
            key = "current_price_usd" if historical else "price_usd"
            count_key = "observation_count" if historical else "sample_count"
            count = data[count_key]
            price = _price(data[key])
            if (
                data.get("currency") != "USD"
                or data.get("unit") is not None
                or type(count) is not int
                or count < 1
            ):
                raise ValueError("missing provenance")
            updated = _day(data["updated"])
            observed = {
                **arguments,
                key: price,
                "currency": "USD",
                "unit": None,
                count_key: count,
                "updated": updated,
                "forecast_available": False,
            }
            if historical:
                observed.update(_history(data, updated, count, price))
            elif data.get("aggregation") == "mean_last_7_days":
                observed["aggregation"] = "mean_last_7_days"
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            return _unavailable("market_observations_unavailable")
        return {
            "type": "price_history" if historical else "price_current",
            "response": (
                "المتاح سجل أسعار تاريخي، ولا يتوفر نموذج توقع للسعر المستقبلي. "
                if historical
                else ""
            )
            + f"السعر المرصود حتى {updated} هو {price} دولار. وحدة التسعير غير مسجلة؛ لا يُفترض أنه سعر الكيلوغرام.",
            "structured": observed,
            "actionable": False,
            "sources": ["SAHOOL market price observations"],
        }


def _day(value: str) -> str:
    day = date.fromisoformat(value)
    if value != day.isoformat() or day > datetime.now(UTC).date():
        raise ValueError("invalid observation date")
    return value


def _price(value: Any) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
        raise ValueError("price not observed")
    return value


def _history(data: dict, updated: str, count: int, price: float) -> dict:
    # The owner emits the seven most recent daily means in descending order.
    start = _day(data["period_start"])
    points = data["trend_data"]
    if not isinstance(points, list) or len(points) != min(7, count):
        raise ValueError("invalid number of market observations")
    trend = [{"date": _day(p["date"]), "price_usd": _price(p["price_usd"])} for p in points]
    days = [p["date"] for p in trend]
    if (
        days != sorted(set(days), reverse=True)
        or days[0] != updated
        or trend[0]["price_usd"] != price
        or days[-1] < start
        or (count <= 7 and days[-1] != start)
    ):
        raise ValueError("inconsistent market observations")
    # A daily mean occupies one calendar day. Missing days are allowed, but
    # all omitted means must predate the seven newest ones. The owner reads
    # an inclusive CURRENT_DATE - 30 days window.
    first = date.fromisoformat(start)
    hidden = count - len(days)
    if (date.fromisoformat(updated) - first).days > 30 or (
        date.fromisoformat(days[-1]) - first
    ).days < hidden:
        raise ValueError("impossible market observation window")
    # Older producers did not send a baseline. Only a complete series can
    # supply the missing endpoint without guessing.
    baseline = _price(
        data.get("period_start_price_usd", None if hidden else trend[-1]["price_usd"])
    )
    if not hidden and baseline != trend[-1]["price_usd"]:
        raise ValueError("inconsistent market baseline")
    expected = round((price - baseline) / baseline * 100, 2) if count > 1 else None
    change = data.get("historical_change_pct")
    if change != expected or (
        change is not None and (type(change) not in (float, int) or not math.isfinite(change))
    ):
        raise ValueError("invalid historical change")
    return {
        "period_start": start,
        "period_start_price_usd": baseline,
        "trend_data": trend,
        "historical_change_pct": expected,
    }


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _unavailable(reason: str) -> dict:
    return {
        "type": "unavailable",
        "response": "لا تتوفر بيانات سوق موثقة لهذا الطلب أو أن الوظيفة المطلوبة غير متاحة حالياً.",
        "structured": {"status": "unavailable", "reason": reason},
        "actionable": False,
        "sources": [],
    }
