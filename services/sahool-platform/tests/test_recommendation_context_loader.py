import asyncio
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api import recommendation_context_loader as loader
from api.recommendations_hub import RecommendationContext, evaluate_recommendations
from fastapi import HTTPException


def weather(monkeypatch, daily, current, history):
    monkeypatch.setattr(loader.weather, "forecast_readings", daily)
    monkeypatch.setattr(loader.weather, "current_reading", current)
    monkeypatch.setattr(loader, "_historical_rain_3d_mm", history)


def sample():
    return RecommendationContext(
        "field", "wheat", "development", date(2026, 5, 1), date(2026, 4, 8)
    )


@pytest.mark.asyncio
async def test_forecast_survives_current_timeout_and_preserves_zero(monkeypatch):
    cancelled = asyncio.Event()

    async def hanging(*args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    daily = AsyncMock(return_value=[SimpleNamespace(et0_mm=5, precipitation_mm=0)] * 3)
    weather(monkeypatch, daily, hanging, AsyncMock(return_value=0))
    ctx = sample()
    ok, missing = await loader.load_weather(ctx, 1, 1, timeout=0.05)
    assert not ok and cancelled.is_set()
    assert ctx.et0_mm == 5 and ctx.forecast_rain_mm == ctx.rain_mm_3d == 0
    outcomes = evaluate_recommendations(ctx, unavailable=missing)
    assert {r.category for r in outcomes.recommendations} == {"irrigation", "fertilizer", "yield"}
    assert next(e for e in outcomes.engines if e.id == "disease").status == "unavailable"
    daily.assert_awaited_once()


@pytest.mark.asyncio
async def test_forecast_error_does_not_erase_disease_inputs(monkeypatch):
    weather(
        monkeypatch,
        AsyncMock(side_effect=RuntimeError),
        AsyncMock(return_value=SimpleNamespace(temperature_c=23, humidity_pct=75)),
        AsyncMock(return_value=0),
    )
    ctx = sample()
    _, missing = await loader.load_weather(ctx, 1, 2)
    assert ctx.forecast_rain_mm is None and ctx.rain_mm_3d == 0
    assert "disease" in [
        r.category for r in evaluate_recommendations(ctx, unavailable=missing).recommendations
    ]


@pytest.mark.asyncio
async def test_access_failure_is_not_silently_downgraded(monkeypatch):
    weather(monkeypatch, AsyncMock(side_effect=HTTPException(403)), AsyncMock(), AsyncMock())
    with pytest.raises(HTTPException) as caught:
        await loader.load_weather(sample(), 1, 1)
    assert caught.value.detail == "weather_authorization_failed"


@pytest.mark.asyncio
async def test_context_change_during_weather_stops_projection(monkeypatch):
    from contextlib import asynccontextmanager

    import api.main  # noqa: F401
    from api import field_state_projection
    from api.routers import fields
    from core.canonical_field_state import DecisionScope

    @asynccontextmanager
    async def lease(_user):
        yield object()

    scope = DecisionScope("t", "farm", "field", "old", "geometry", "policy")
    record = loader.FieldInputs(scope, 1, 2, "wheat", None, date(2026, 1, 1), 1.0, None)
    reads = AsyncMock(side_effect=[record, replace(record, scope=replace(scope, season_id="new"))])
    monkeypatch.setattr(fields, "tenant_connection", lease)
    monkeypatch.setattr(loader, "read_field_inputs", reads)
    monkeypatch.setattr(loader, "load_weather", AsyncMock(return_value=(False, frozenset())))
    projection = AsyncMock()
    monkeypatch.setattr(field_state_projection, "recompute_field_state", projection)
    with pytest.raises(HTTPException) as error:
        await fields.field_recommendations("field", user=object())
    assert error.value.status_code == 409
    projection.assert_not_awaited()
