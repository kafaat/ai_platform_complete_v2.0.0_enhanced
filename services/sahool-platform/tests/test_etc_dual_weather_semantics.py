"""AGR-001: daily ETc uses daily humidity and mean wind converted from 10 m to 2 m.

Only transport/database edges are replaced. The owner-view adapter, route and ET0
client execute their real source, so losing a field at any seam breaks the tests.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, timedelta
from inspect import signature
from types import SimpleNamespace

import api.main  # noqa: F401 — initialise the router registry before individual routers
import pytest
from api import weather_service_client
from api.routers import etc_dual
from api.routers.crop_twin import CropTwinComposeRequest
from api.water_balance_models import WaterBalanceRequest
from core.engines.fao56 import fractional_cover_from_ndvi
from fastapi import HTTPException
from pydantic import ValidationError

pytestmark = pytest.mark.unit

DAILY = {
    "date": "2026-06-29",
    "temp_max_c": 34.0,
    "temp_min_c": 18.0,
    "wind_max_ms": 10.0,
    "wind_mean_10m_ms": 2.0,
    "rh_mean_pct": 55.0,
    "solar_radiation_mj_m2": 24.0,
}


def _weather_transport(monkeypatch, day, *, current_humidity=20.0):
    paths = []

    async def get_json(path, **_kwargs):
        paths.append(path)
        if path.endswith("/current"):
            return {"humidity_pct": current_humidity}
        assert path.endswith("/forecast")
        return {"days": [day]}

    monkeypatch.setattr(weather_service_client, "weather_get_json", get_json)
    return paths


def test_daily_adapter_retains_mean_measurements():
    day = weather_service_client.daily_from_view({"days": [DAILY]})[0]
    assert day.wind_mean_10m_ms == 2.0
    assert day.rh_mean_pct == 55.0
    assert day.wind_max_ms == 10.0  # still available for consumers of daily maxima


@pytest.mark.parametrize("current_humidity,maximum_wind", [(20.0, 10.0), (80.0, 200.0)])
async def test_daily_weather_is_independent_of_current_humidity_and_maximum_wind(
    monkeypatch, current_humidity, maximum_wind
):
    paths = _weather_transport(
        monkeypatch,
        {**DAILY, "wind_max_ms": maximum_wind},
        current_humidity=current_humidity,
    )
    weather, source = await etc_dual._resolve_weather(
        etc_dual.EtcDualRequest(day_of_year=180), field_lat=15.5, field_lon=44.0
    )
    assert source == "weather-service"
    # FAO-56 Eq. 47: 2 m/s at 10 m becomes approximately 1.496 m/s at 2 m.
    assert weather.wind_speed_m_s == pytest.approx(1.496, abs=0.0005)
    assert weather.humidity_pct == 55.0
    assert weather.day_of_year == 180
    assert len(paths) == 1 and paths[0].endswith("/forecast")


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("wind_mean_10m_ms", None),
        ("wind_mean_10m_ms", -1.0),
        ("wind_mean_10m_ms", float("nan")),
        ("wind_mean_10m_ms", float("inf")),
        ("wind_mean_10m_ms", True),
        ("rh_mean_pct", None),
        ("rh_mean_pct", -1.0),
        ("rh_mean_pct", 101.0),
        ("rh_mean_pct", float("nan")),
        ("rh_mean_pct", float("inf")),
        ("rh_mean_pct", True),
    ],
)
async def test_invalid_daily_means_cannot_borrow_a_maximum_or_current_reading(
    monkeypatch, field, bad_value
):
    _weather_transport(monkeypatch, {**DAILY, field: bad_value})
    with pytest.raises(HTTPException) as error:
        await etc_dual._resolve_weather(etc_dual.EtcDualRequest(), field_lat=15.5, field_lon=44.0)
    assert error.value.status_code == 503
    assert field in str(error.value.detail)


@pytest.mark.parametrize("field", ["wind_mean_10m_ms", "rh_mean_pct"])
async def test_absent_daily_mean_is_reported_even_when_other_statistics_exist(monkeypatch, field):
    _weather_transport(monkeypatch, {key: value for key, value in DAILY.items() if key != field})
    with pytest.raises(HTTPException) as error:
        await etc_dual._resolve_weather(etc_dual.EtcDualRequest(), field_lat=15.5, field_lon=44.0)
    assert error.value.status_code == 503
    assert field in str(error.value.detail)


@pytest.mark.parametrize("humidity", [0.0, 100.0])
async def test_observed_calm_and_humidity_endpoints_remain_valid(monkeypatch, humidity):
    _weather_transport(monkeypatch, {**DAILY, "wind_mean_10m_ms": 0.0, "rh_mean_pct": humidity})
    weather, source = await etc_dual._resolve_weather(
        etc_dual.EtcDualRequest(), field_lat=15.5, field_lon=44.0
    )
    assert source == "weather-service"
    assert weather.wind_speed_m_s == 0.0
    assert weather.humidity_pct == humidity


async def _route_answer(
    monkeypatch, *, freshness, prefer_fresh_ndvi=False, ndvi=None, stored_image="approved"
):
    _weather_transport(monkeypatch, DAILY)

    async def newest(_field_id, *, tenant_id, since, before):
        """raster asked about the image of the stored value."""
        assert (tenant_id, since) == ("tenant-weather-test", freshness["ndvi_date"])
        if stored_image == "unread":
            raise ValueError("raster did not answer about approved images")
        return (freshness["ndvi_mean"], since, 1) if stored_image == "approved" else None

    monkeypatch.setattr(etc_dual, "newest_approved_ndvi", newest)
    posted = []

    async def post_json(path, *, json_body, tenant_id):
        posted.append((path, json_body, tenant_id))
        return {
            "product": "et0",
            "unit": "mm/day",
            "et0_mm": 5.63,
            "method": "fao56_penman_monteith",
            "quality_status": "validated",
            "input_completeness": 1.0,
            "formula_version": "test-owner",
            "valid_time": None,
            "weather_snapshot_id": "test-snapshot",
            "missing_inputs": [],
            "invalid_inputs": [],
            "limitations": [],
        }

    class FieldConnection:
        async def fetchrow(self, _sql, _field_id):
            return {"crop": "sorghum", "planting_date": None, "lat": 15.5, "lon": 44.0}

    @asynccontextmanager
    async def tenant_connection(_user):
        yield FieldConnection()

    async def assert_field(_connection, _field_id):
        return None

    async def gathered(_connection, _field_id):
        return freshness

    monkeypatch.setattr(weather_service_client, "weather_post_json", post_json)
    monkeypatch.setattr(etc_dual.platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(etc_dual, "tenant_connection", tenant_connection)
    monkeypatch.setattr(etc_dual, "_assert_field_in_tenant", assert_field)
    monkeypatch.setattr(etc_dual, "gather_field_freshness", gathered)
    result = await etc_dual.field_etc_dual(
        etc_dual.EtcDualRequest(
            day_of_year=180,
            elevation_m=1800.0,
            days_after_planting=30,
            prefer_fresh_ndvi=prefer_fresh_ndvi,
            ndvi=ndvi,
        ),
        field_id="field-weather-test",
        user=SimpleNamespace(tenant_id="tenant-weather-test"),
    )
    return result, posted


async def test_route_sends_daily_inputs_to_existing_et0_owner_and_uses_its_result(monkeypatch):
    result, posted = await _route_answer(monkeypatch, freshness={})
    assert len(posted) == 1
    path, inputs, tenant_id = posted[0]
    assert path == "/v1/weather/agro/et0" and tenant_id == "tenant-weather-test"
    assert inputs["wind_2m_ms"] == pytest.approx(1.496, abs=0.0005)
    assert inputs["rh_mean_pct"] == 55.0
    assert inputs["solar_rad_mj_m2"] == 24.0
    assert result["weather_source"] == "weather-service"
    assert result["et0_mm"] == result["et0"]["et0_mm"] == 5.63
    assert result["et0"]["weather_snapshot_id"] == "test-snapshot"


@pytest.mark.parametrize(
    ("stored_days", "raster_days", "source"),
    [
        (14, None, "imagery_automation_fields"),
        (15, None, "none"),
        (None, None, "none"),
        (40, 14, "raster_fresh_cog"),
        (3, 15, "imagery_automation_fields"),
        (15, 15, "none"),
    ],
)
async def test_an_ndvi_older_than_its_limit_does_not_set_the_crop_coefficient(
    monkeypatch, stored_days, raster_days, source
):
    """Weeks-old NDVI of a crop that has since grown moved Kcb, whichever store it came from."""

    def day(ago):
        return None if ago is None else date.today() - timedelta(days=ago)

    async def raster(_field_id, _tenant_id):
        return (None, None) if raster_days is None else (0.5, day(raster_days))

    monkeypatch.setattr(etc_dual, "_fetch_fresh_ndvi", raster)
    result, _posted = await _route_answer(
        monkeypatch,
        freshness={"ndvi_mean": 0.4, "ndvi_date": day(stored_days)},
        prefer_fresh_ndvi=True,
    )
    expected = {
        "raster_fresh_cog": (0.5, day(raster_days)),
        "imagery_automation_fields": (0.4, day(stored_days)),
        "none": (None, None),
    }[source]
    used = result["ndvi"]
    assert (used["source"], used["used"]) == (source, expected[0])
    assert used["date"] == (expected[1].isoformat() if expected[1] else None)


async def _no_fresh_image(_field_id, _tenant_id):
    return None, None


@pytest.mark.parametrize("prefer_fresh_ndvi", [False, True])
async def test_the_stored_ndvi_of_a_withdrawn_image_leaves_kcb_to_the_crop_age(
    monkeypatch, prefer_fresh_ndvi
):
    monkeypatch.setattr(etc_dual, "_fetch_fresh_ndvi", _no_fresh_image)
    ask = {"freshness": {"ndvi_mean": 0.8, "ndvi_date": date.today()}}
    ask |= {"prefer_fresh_ndvi": prefer_fresh_ndvi}
    withdrawn, _ = await _route_answer(monkeypatch, stored_image="withdrawn", **ask)
    by_age, _ = await _route_answer(monkeypatch, freshness={})
    assert withdrawn["ndvi"] == {"used": None, "source": "none", "date": None}
    assert withdrawn["etc_dual_mm"] == by_age["etc_dual_mm"]
    kept, _ = await _route_answer(monkeypatch, **ask)
    assert kept["ndvi"]["used"] == 0.8 and kept["etc_dual_mm"] != by_age["etc_dual_mm"]


@pytest.mark.parametrize("prefer_fresh_ndvi", [False, True])
async def test_no_crop_water_is_given_from_a_stored_ndvi_raster_cannot_confirm(
    monkeypatch, prefer_fresh_ndvi
):
    monkeypatch.setattr(etc_dual, "_fetch_fresh_ndvi", _no_fresh_image)
    with pytest.raises(HTTPException) as refused:
        await _route_answer(
            monkeypatch,
            freshness={"ndvi_mean": 0.8, "ndvi_date": date.today()},
            prefer_fresh_ndvi=prefer_fresh_ndvi,
            stored_image="unread",
        )
    assert refused.value.status_code == 503 and "raster_lookup_failed" in refused.value.detail


async def test_a_typed_ndvi_and_a_fresh_image_ask_nothing_about_the_stored_one(monkeypatch):
    stored = {"ndvi_mean": 0.8, "ndvi_date": date.today()}
    typed, _ = await _route_answer(monkeypatch, freshness=stored, ndvi=0.3, stored_image="unread")
    assert typed["ndvi"]["source"] == "request"

    async def fresh(_field_id, _tenant_id):
        return 0.6, date.today()

    monkeypatch.setattr(etc_dual, "_fetch_fresh_ndvi", fresh)
    seen, _ = await _route_answer(
        monkeypatch, freshness=stored, prefer_fresh_ndvi=True, stored_image="unread"
    )
    assert seen["ndvi"]["source"] == "raster_fresh_cog"


@pytest.mark.parametrize("prefer_fresh_ndvi", [False, True])
async def test_a_typed_ndvi_does_not_take_the_day_of_the_stored_image(
    monkeypatch, prefer_fresh_ndvi
):
    result, _posted = await _route_answer(
        monkeypatch,
        freshness={"ndvi_mean": 0.6, "ndvi_date": date.today()},
        prefer_fresh_ndvi=prefer_fresh_ndvi,
        ndvi=0.0,
    )
    assert result["ndvi"] == {"used": 0.0, "source": "request", "date": None}


@pytest.mark.parametrize(
    "ask",
    [
        lambda **ndvi: etc_dual.EtcDualRequest(**ndvi),
        lambda **ndvi: WaterBalanceRequest(crop="wheat", t_min_c=15.0, t_max_c=30.0, **ndvi),
        lambda **ndvi: CropTwinComposeRequest(crop="wheat", **ndvi),
    ],
    ids=["etc", "water balance", "crop twin"],
)
def test_a_typed_ndvi_that_cannot_be_is_refused_before_it_sets_the_water(ask):
    """Kc is cut to its two ends: 75 typed for 0.75 asked for the water of a full canopy."""
    for value in (75, 1.0001, -1.0001, float("nan"), float("inf"), True, "0.5"):
        with pytest.raises(ValidationError) as refused:
            ask(ndvi=value)
        assert [error["loc"] for error in refused.value.errors()] == [("ndvi",)]
    for value in (-1, 0, 0.5, 1, None):
        assert ask(ndvi=value).ndvi == value


@pytest.mark.parametrize("end", ["ndvi_bare", "ndvi_full"])
def test_the_ndvi_of_bare_and_of_full_ground_can_be_one(end):
    for value in (float("nan"), 15, -2):
        with pytest.raises(ValidationError):
            etc_dual.EtcDualRequest(**{end: value})
    assert getattr(etc_dual.EtcDualRequest(**{end: 0.3}), end) == 0.3


def test_ground_nobody_described_is_bare_and_full_as_the_engine_has_it():
    engine = signature(fractional_cover_from_ndvi).parameters
    request = etc_dual.EtcDualRequest()
    for end in ("ndvi_bare", "ndvi_full"):
        assert getattr(request, end) == engine[end].default
