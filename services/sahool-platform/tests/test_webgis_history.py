"""Both readers consume the same validated series outside the DB transaction."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api import raster_service_client as client
from api.routers.regional_bulletin import _approved_records

POINT = dict(
    mean=0.25, datetime="2024-01-01", scene_id="one", geometry_revision=2, quality_gate_passed=True
)


def series(*points):
    return dict(field_id="A", index="ndvi", available=True, real_data=True, points=list(points))


def install(monkeypatch, *points):
    stub = AsyncMock(return_value=series(*points))
    monkeypatch.setattr(client, "raster_get_json", stub)
    return stub


@pytest.mark.parametrize(
    "change",
    [
        {"mean": float("nan")},
        {"mean": True},
        {"mean": -1.1},
        {"geometry_revision": 1},
        {"geometry_revision": None},
        {"quality_gate_passed": False},
        {"quality_gate_passed": None},
        {"scene_id": ""},
        {"tenant_id": "other"},
        {"datetime": "2999-01-01"},
        {"field_id": "B"},
    ],
)
def test_unqualified_day(monkeypatch, change):
    install(monkeypatch, {**POINT, **change})
    assert asyncio.run(client.approved_field_history("A", "t", 2)) == []


def test_bulletin_filters_before_count_and_mean(monkeypatch):
    stub = install(
        monkeypatch,
        POINT,
        dict(POINT, datetime="2024-01-02", scene_id="two", mean=0.75),
        dict(POINT, datetime="2024-01-03", quality_gate_passed=False),
    )
    rows = [dict(tenant_id="t", field_id="A", gov="g", revision=2)]
    (result,) = asyncio.run(_approved_records(rows, "t"))
    assert (result["ndvi_current"], result["ndvi_historical_mean"], result["scene_count"]) == (
        0.75,
        0.5,
        2,
    )
    assert stub.await_args.kwargs["params"]["validated_ndvi"] == "true"
    assert stub.await_args.kwargs["tenant_id"] == "t"


def test_invalid_scope_or_duplicate_day(monkeypatch):
    stub = install(monkeypatch, POINT, POINT)
    with pytest.raises(ValueError):
        asyncio.run(client.approved_field_history("A", "t", 2))
    with pytest.raises(ValueError):
        asyncio.run(client.approved_field_history("B", "t", 2))
    assert asyncio.run(client.approved_field_history("A", "t", None)) == []
    assert stub.await_count == 2


def test_bulletin_does_not_publish_partial_outage(monkeypatch):
    stub = install(monkeypatch, POINT)
    stub.side_effect = TimeoutError()
    with pytest.raises(ExceptionGroup):
        asyncio.run(_approved_records([dict(tenant_id="t", field_id="A", revision=2)], "t"))


def test_card_scene_and_history_have_same_origin(monkeypatch):
    from api import platform_runtime
    from api.routers import field_intelligence as card
    from core import field_intelligence_adapters as adapters

    for name in (
        "fetch_provider_status",
        "fetch_terrain_summary",
        "fetch_soil_baseline",
        "weather_forecast_adapter",
    ):
        monkeypatch.setattr(adapters, name, lambda *a, **k: None)
    stub = install(
        monkeypatch, POINT, dict(POINT, datetime="2024-01-03", scene_id="bad", geometry_revision=1)
    )

    @asynccontextmanager
    async def connection(user):
        yield SimpleNamespace(fetchval=AsyncMock(return_value=2))
        assert not stub.await_count

    monkeypatch.setattr(platform_runtime, "tenant_connection", connection)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", object())
    signals = asyncio.run(card._fetch_card_signals(SimpleNamespace(tenant_id="t"), "A"))
    assert signals["ndvi_current"] == 0.25
    assert signals["latest_scene"]["scene_id"] == "one"
    assert signals["latest_scene"]["acquisition_date"] == "2024-01-01"


@pytest.mark.parametrize("manual,wrong", [(False, False), (True, False), (False, True)])
def test_preview_is_field_bound_and_manual_values_are_preserved(monkeypatch, manual, wrong):
    from api.routers import fields

    @asynccontextmanager
    async def connection(user):
        yield SimpleNamespace(
            fetchrow=AsyncMock(
                return_value={
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]
                        ],
                    },
                    "elevation_m": 55 if manual else None,
                    "slope_pct": None,
                    "aspect": None,
                }
            )
        )

    monkeypatch.setattr(fields, "tenant_connection", connection)
    raster = AsyncMock(
        return_value=dict(
            field_id="B" if wrong else "A",
            computed=True,
            source="dem",
            elevation_m={"mean": 345},
            surface={"rows_m": [[344, 344], [346, 346]], "dx_m": 3, "dy_m": 3},
        )
    )
    monkeypatch.setattr(fields, "raster_get_field_terrain", raster)
    result = asyncio.run(
        fields.get_field_terrain("A", SimpleNamespace(tenant_id="t"), include_surface=True)
    )
    assert raster.await_args.kwargs["include_surface"] is True
    assert raster.await_args.kwargs["tenant_id"] == "t"
    assert ("terrain_preview" in result) is not wrong
    assert result["dem_auto_fill"]["available"] is (not manual and not wrong)
    assert "surface" not in (result["dem_auto_fill"]["computed"] or {})
