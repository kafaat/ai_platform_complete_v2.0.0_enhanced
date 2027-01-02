"""Agricultural screens, alert grades and approved weather evidence."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api import weather_alerts
from api.alert_delivery import AlertInput, NotificationPrefs, select_channels
from api.alert_exposure import field_assessment, field_exposure, forecast_peak
from api.alert_rules import (
    AlertThresholds,
    FieldAlertContext,
    alert_types_without_data,
    evaluate_field_alerts,
    hazard_gaps,
    previous_severity,
    says_nothing_new,
)
from api.operations_summary import shape_operations_summary
from api.soil_telemetry import pick_latest_soil_moisture
from api.weather_alerts import point_freshness, weather_alert_rows_to_persist
from core.alert_delivery import _filter_by_severity, select_channels_for_user
from core.alert_engine import summarize_alerts

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
DRY = FieldAlertContext(
    field_id="f",
    season_id="s",
    weather_point_covered=True,
    soil_moisture_pct=20,
    historical_rain_mm_3d=0,
    forecast_rain_mm=0,
    forecast_peak_daily_mm=0,
)
WET = replace(DRY, historical_rain_mm_3d=20, forecast_rain_mm=30, forecast_peak_daily_mm=20)


def grades(ctx, thresholds=None):
    return {a.alert_type: a.severity for a in evaluate_field_alerts(ctx, thresholds)}


def test_drought_requires_a_dry_history_forecast_and_eligible_soil_measurement():
    assert grades(DRY)["drought_risk"] == "watch"
    assert grades(replace(DRY, growth_stage="mid"))["drought_risk"] == "warning"
    assert "drought_risk" not in grades(replace(DRY, historical_rain_mm_3d=1))
    assert "drought_risk" not in grades(replace(DRY, forecast_rain_mm=1, forecast_peak_daily_mm=1))
    assert "drought_risk" not in grades(DRY, AlertThresholds(LOW_MOISTURE_SOIL_PCT=20))
    for changed in (
        dict(soil_moisture_unit_kind="vwc_pct"),
        dict(soil_moisture_pct=None, irrigation_need_mm=40),
        dict(soil_moisture_pct=float("nan")),
        dict(soil_moisture_pct=-1),
    ):
        ctx = replace(DRY, **changed)
        assert "drought_risk" not in grades(ctx)
        assert "drought_risk" in alert_types_without_data(ctx)


def test_flood_needs_antecedent_rain_and_a_heavy_day_not_merely_a_wet_forecast():
    assert grades(WET)["flood_risk"] == "watch"
    assert (
        grades(replace(WET, forecast_rain_mm=45, forecast_peak_daily_mm=40))["flood_risk"]
        == "warning"
    )
    for ctx in (replace(WET, historical_rain_mm_3d=0), replace(WET, forecast_peak_daily_mm=10)):
        assert "flood_risk" not in grades(ctx)
        assert "heavy_rain" in grades(ctx)


@pytest.mark.parametrize(
    "change",
    [
        {"season_id": None},
        {"weather_point_covered": False},
        {"weather_point_covered": None},
        {"historical_rain_mm_3d": None, "rain_mm_3d": 45},
        {"forecast_peak_daily_mm": None},
        {"historical_rain_mm_3d": True},
        {"historical_rain_mm_3d": float("inf")},
    ],
)
def test_unconfirmed_exposure_is_unknown_for_both_hazards(change):
    for base in (DRY, WET):
        ctx = replace(base, **change)
        assert all(hazard_gaps(ctx).values())
        assert not {"drought_risk", "flood_risk"}.intersection(grades(ctx))


@pytest.mark.asyncio
@pytest.mark.parametrize("lat,lon", [(None, 44.0), (15.0, None)])
async def test_weather_requires_both_field_coordinates(lat, lon):
    from fastapi import HTTPException

    conn = AsyncMock()
    conn.fetchrow.return_value = {"lat": lat, "lon": lon, "season_id": None, "crop": "wheat"}
    with pytest.raises(HTTPException) as error:
        await field_exposure(conn, "tenant", "field")
    assert error.value.status_code == 422


def test_a_repeated_forecast_day_cannot_replace_the_missing_next_day():
    today = NOW.date()
    days = [
        SimpleNamespace(date=(today + timedelta(days=i)).isoformat(), precipitation_mm=10 * i)
        for i in range(3)
    ]
    assert forecast_peak(days, 30, today) == 20
    assert forecast_peak([days[0], days[1], days[1]], 20, today) is None


def test_grades_are_consistent_from_review_to_delivery_and_summary():
    levels = ["info", "watch", "warning", "critical"]
    rows = [{"type": "frost", "severity": level} for level in levels]
    channels = [SimpleNamespace(name="log"), SimpleNamespace(name="email")]
    active = []
    for i, level in enumerate(levels):
        summary = summarize_alerts(rows[: i + 1])
        assert summary["top_priority"] == rows[i]
        assert summary["by_severity"]["watch"] == int(i >= 1)
        assert summary["has_critical"] == (level == "critical")
        selected = select_channels_for_user(
            {"min_severity": "watch", "email_enabled": True}, level, channels
        )
        assert selected == (channels if i else channels[:1])
        told = ("frost_risk", level, "frost")
        assert previous_severity(told, active) == (levels[i - 1] if i else None)
        assert not says_nothing_new(told, active)
        active.append(told)
        assert all(says_nothing_new(previous, active) for previous in active)
        assert [r["severity"] for r in weather_alert_rows_to_persist(rows, level)] == levels[i:]
        assert _filter_by_severity(rows, level) == rows[i:]
    summary = shape_operations_summary({"alerts_active": dict.fromkeys(levels, 1)})
    assert summary["alerts"]["active_total"] == 4
    prefs = NotificationPrefs(
        min_severity="watch", email_enabled=True, sms_enabled=True, email_address="test@example.org"
    )
    assert [m.channel for m in select_channels(prefs, AlertInput("drought_risk", "watch"))] == [
        "email"
    ]
    assert not select_channels(prefs, AlertInput("drought_risk", "info"))


def test_stale_observation_survives_refetch_and_missing_history_names_forecast_fallback():
    sample = {"service_sample": {"valid_time": (NOW - timedelta(days=2)).isoformat()}}
    fresh = point_freshness(sample, "refreshed", 1, None, now=NOW)
    assert fresh["is_stale"] and fresh["age_seconds"] == 172800
    assert fresh["fetch_age_seconds"] == 1
    assert (
        point_freshness({}, "fresh", 0, None, now=NOW)["fallback_reason"]
        == "observation_time_unknown"
    )
    assert (
        point_freshness(sample, "fresh", 0, "private provider error", now=NOW)["fallback_reason"]
        == "upstream_error"
    )
    reading = pick_latest_soil_moisture(
        [
            dict(
                recorded_at=NOW - timedelta(days=3),
                value=5,
                unit="available_pct",
                quality_status="accepted",
            )
        ]
    )
    current = SimpleNamespace(
        valid_time=None, timestamp=None, quality_status=None, canonical_state_id=None
    )
    ctx = replace(WET, historical_rain_mm_3d=None, rain_mm_3d=30, soil_moisture_pct=None)
    report = field_assessment(ctx, {}, current, reading, None, AlertThresholds(), now=NOW)
    assert report["rain"]["disease_rain_source"] == "forecast_fallback"
    assert report["rain"]["fallback_reason"] == "historical_rain_incomplete"
    soil = report["freshness"]["soil"]
    assert soil["age_seconds"] == 259200 and soil["freshness"] == "stale"
    assert not soil["used"] and soil["fallback_reason"] == "ineligible_reading"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["humidity", "operation", "model", "rules", "freshness"])
async def test_same_rows_different_evidence_is_refused_before_any_database_io(monkeypatch, change):
    from api.routers import weather

    sample = {"temperature_2m_c": 41, "relative_humidity_2m_pct": 45, "model_version": "v1"}
    plan = {
        "operations": [
            {"cache_state": "refreshed", "cache_age_s": 0, "sample": {"humidity_pct": 45}}
        ]
    }
    provider = AsyncMock(return_value=(sample, "refreshed", 0, None))
    monkeypatch.setattr(weather, "_get_weather_sample_cached", provider)
    monkeypatch.setattr(weather, "weather_operation_plan", AsyncMock(return_value=plan))
    user = SimpleNamespace(tenant_id="t", user_id="actor")
    request = weather.WeatherAlertsNotifyRequest(field_id="f", lat=15, lon=44, dry_run=True)
    old = await weather.weather_alerts_notify(request, user)
    plan["operations"][0].update(cache_state="fresh", cache_age_s=20)
    provider.return_value = (sample, "fresh", 20, None)
    assert (await weather.weather_alerts_notify(request, user))["preview_digest"] == old[
        "preview_digest"
    ]
    if change == "humidity":
        sample["relative_humidity_2m_pct"] = 46
    elif change == "operation":
        plan["operations"][0]["sample"]["humidity_pct"] = 46
    elif change == "model":
        sample["model_version"] = "v2"
    elif change == "rules":
        monkeypatch.setattr(weather_alerts, "WEATHER_ALERT_RULES_VERSION", "next")
    else:
        provider.return_value = (sample, "stale_fallback", 20, None)
    new = await weather.weather_alerts_notify(request, user)
    assert old["would_notify"] == new["would_notify"] and old["would_notify"]
    request.expected_preview_digest = old["preview_digest"]
    request.dry_run = False
    with pytest.raises(weather.HTTPException) as stale:
        await weather.weather_alerts_notify(request, user)
    assert stale.value.status_code == 409
