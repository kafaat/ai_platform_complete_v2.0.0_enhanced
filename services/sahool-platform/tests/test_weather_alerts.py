"""اختبارات اشتقاق تنبيهات الطقس (derive_weather_alerts) — منطق نقيّ.

تغطّي: رياح قويّة + تأجيل الرشّ لعيّنة رياح/مطر مرتفعة، صقيع لحرارة تحت الصفر،
موجة حرّ لحرارة عالية جدّاً، وفرصة رشّ ممتازة لجوّ هادئ/جافّ. كما تثبّت تسجيل
نقطة ``/api/v1/weather/alerts`` على راوتر الطقس بطريقة GET (تعاقُد سطح الـAPI).
لا حاجة لقاعدة بيانات أو خدمات خارجيّة.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

_CORE = os.path.join(os.path.dirname(__file__), "..", "..", "sahool-platform")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

from api.weather_alerts import derive_weather_alerts  # noqa: E402


def _types(alerts: list[dict]) -> set[str]:
    return {a["type"] for a in alerts}


def test_strong_wind_and_postpone_spray_for_high_wind_rain():
    sample = {
        "wind_speed_10m_kmh": 32.0,
        "wind_gusts_10m_kmh": 48.0,
        "precipitation_mm": 1.5,
        "temperature_2m_c": 24.0,
        "relative_humidity_2m_pct": 60.0,
    }
    alerts = derive_weather_alerts(sample, None)
    t = _types(alerts)
    assert "strong_wind" in t
    assert "postpone_spray" in t
    assert "excellent_spray_window" not in t
    sw = next(a for a in alerts if a["type"] == "strong_wind")
    assert sw["severity"] in {"warning", "critical"}
    assert sw["title_ar"] == "رياح قويّة"


def test_frost_for_subzero_temps():
    sample = {
        "temperature_2m_c": -3.0,
        "wind_speed_10m_kmh": 4.0,
        "precipitation_mm": 0.0,
        "relative_humidity_2m_pct": 70.0,
    }
    alerts = derive_weather_alerts(sample, None)
    frost = next(a for a in alerts if a["type"] == "frost")
    assert frost["severity"] == "critical"
    assert frost["title_ar"] == "صقيع"
    # حرارة تحت الصفر تمنع الرشّ أيضاً.
    assert "postpone_spray" in _types(alerts)


def test_heat_wave_for_very_hot():
    sample = {
        "temperature_2m_c": 43.0,
        "wind_speed_10m_kmh": 6.0,
        "precipitation_mm": 0.0,
        "relative_humidity_2m_pct": 20.0,
    }
    alerts = derive_weather_alerts(sample, None)
    heat = next(a for a in alerts if a["type"] == "heat_wave")
    assert heat["severity"] == "critical"
    assert heat["title_ar"] == "موجة حرّ"


def test_excellent_spray_window_for_calm_dry():
    sample = {
        "temperature_2m_c": 24.0,
        "wind_speed_10m_kmh": 8.0,
        "wind_gusts_10m_kmh": 12.0,
        "precipitation_mm": 0.0,
        "relative_humidity_2m_pct": 50.0,
    }
    alerts = derive_weather_alerts(sample, None)
    t = _types(alerts)
    assert "excellent_spray_window" in t
    assert "postpone_spray" not in t
    assert "strong_wind" not in t


def test_possible_disease_high_humidity_mild_temp():
    sample = {
        "temperature_2m_c": 22.0,
        "wind_speed_10m_kmh": 5.0,
        "precipitation_mm": 0.0,
        "relative_humidity_2m_pct": 93.0,
    }
    alerts = derive_weather_alerts(sample, None)
    assert "possible_disease" in _types(alerts)


def test_empty_sample_is_safe():
    alerts = derive_weather_alerts({}, None)
    assert "excellent_spray_window" not in _types(alerts)


@pytest.mark.parametrize("bad", [None, False, "0", float("nan"), float("inf"), 10**400])
def test_invalid_or_missing_readings_never_grant_a_window(bad):
    sample = dict(
        temperature_2m_c=22,
        relative_humidity_2m_pct=50,
        wind_speed_10m_kmh=0,
        wind_gusts_10m_kmh=0,
        precipitation_mm=0,
    )
    assert "excellent_spray_window" in _types(derive_weather_alerts(sample))
    for key in sample:
        partial = sample.copy()
        partial.pop(key)
        assert "excellent_spray_window" not in _types(derive_weather_alerts(partial))
        partial[key] = bad
        assert "excellent_spray_window" not in _types(derive_weather_alerts(partial))


def test_incomplete_weather_preserves_negative_evidence():
    from api.routers.weather import _operation_suitability

    assert "postpone_spray" in _types(derive_weather_alerts({"precipitation_mm": 5}))
    for sample in [{}, {"temperature_2m_c": 23}, {"wind_speed_10m_kmh": -1}]:
        result = _operation_suitability(sample, "spraying")
        assert result["score"] == 0 and "insufficient_spray_data" in result["limiting_factors"]


def _load_router():
    pytest.importorskip("fastapi")
    try:
        import api.routers.weather as w
    except ModuleNotFoundError as e:  # تبعيّات المنصّة غائبة محلّيّاً
        pytest.skip(f"platform deps missing: {e}")
    return w


def test_weather_alerts_endpoint_registered_as_get():
    """نقطة /api/v1/weather/alerts مُعرَّفة على راوتر الطقس بطريقة GET."""
    w = _load_router()
    by_path: dict[str, set[str]] = {}
    for r in w.router.routes:
        p = getattr(r, "path", None)
        if p:
            by_path.setdefault(p, set()).update(getattr(r, "methods", set()) or set())
    assert "/api/v1/weather/alerts" in by_path, "نقطة تنبيهات الطقس غير مُعرَّفة"
    assert "GET" in by_path["/api/v1/weather/alerts"], "alerts ليست GET"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


@pytest.mark.parametrize(
    "changed",
    [
        {"wind_speed_10m_kmh": 20},
        {"wind_gusts_10m_kmh": 30},
        {"precipitation_mm": 5},
        *({"temperature_2m_c": temp} for temp in (3, 4, 31, 32, 33, 34, 35, 38)),
        {"relative_humidity_2m_pct": 90},
    ],
)
def test_postponement_cannot_score_as_a_spray_window(changed):
    from api.routers.weather import _operation_suitability

    sample = dict(
        temperature_2m_c=22,
        relative_humidity_2m_pct=50,
        wind_speed_10m_kmh=0,
        wind_gusts_10m_kmh=0,
        precipitation_mm=0,
    )
    assert _operation_suitability(sample, "spraying")["score"] == 1
    sample.update(changed)
    assert "postpone_spray" in _types(derive_weather_alerts(sample))
    assert _operation_suitability(sample, "spraying")["score"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state,error", [("stale_fallback", None), ("fresh", "timeout")])
async def test_stale_observations_preserve_hazards_without_positive_advice(
    monkeypatch, state, error
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.routers import weather

    sample = dict(
        temperature_2m_c=22,
        relative_humidity_2m_pct=50,
        wind_speed_10m_kmh=9,
        wind_gusts_10m_kmh=12,
        precipitation_mm=0,
    )
    monkeypatch.setattr(weather, "weather_operation_plan", AsyncMock(return_value={}))
    monkeypatch.setattr(
        weather, "_get_weather_sample_cached", AsyncMock(return_value=(sample, state, 0, error))
    )
    user = SimpleNamespace(tenant_id="tenant", user_id="actor")
    request = weather.WeatherAlertsNotifyRequest(
        field_id="A", lat=15, lon=44, dry_run=True, min_severity="info"
    )
    for endpoint in (weather.weather_probe, weather.weather_field_summary):
        result = await endpoint(15, 44, "now", "best_match")
        spray = result["operations"]["spraying"]
        assert spray["score"] == 0 and "frame_stale" in spray["limiting_factors"]
    for rain in (0, 5):
        sample["precipitation_mm"] = rain
        alerts = await weather.weather_alerts(15, 44, "best_match", "0")
        preview = await weather.weather_alerts_notify(request, user)
        for response in (alerts, preview):
            kinds = _types(response["alerts"])
            assert "excellent_spray_window" not in kinds
            assert ("postpone_spray" in kinds) == bool(rain)


@pytest.mark.asyncio
@pytest.mark.parametrize("state,error", [("fresh", "timeout"), ("unavailable", None)])
async def test_degraded_point_never_enters_fresh_cache(monkeypatch, state, error):
    from unittest.mock import AsyncMock

    from api.routers import weather
    from api.weather_service_client import PointWeatherSample

    point = PointWeatherSample({"temperature_2m_c": 22}, state, 5, error)
    store = AsyncMock()
    monkeypatch.setattr(weather, "_cache_get_async", AsyncMock(return_value=(None, "miss", None)))
    monkeypatch.setattr(weather, "_cache_set_async", store)
    monkeypatch.setattr(
        weather, "get_point_weather_sample_with_state", AsyncMock(return_value=point)
    )
    result = await weather._get_weather_sample_cached(15, 44, "now", "best_match", "alerts")
    assert result == (point.sample, "stale_fallback", 5, error)
    store.assert_not_awaited()


@pytest.fixture
def calm_spray_plan():
    sample = dict(
        temperature_2m_c=22,
        relative_humidity_2m_pct=50,
        wind_speed_10m_kmh=8,
        wind_gusts_10m_kmh=11,
        precipitation_mm=0,
    )
    frames = [
        {"hour_offset": hour, "operation": {"score": 1.0, "suitability": "recommended"}}
        for hour in [0, 1]
    ]
    plan = {"operations": [{"operation": "spraying", "frames": frames}]}
    return sample, frames, plan


def test_spray_window_respects_now_and_next_hour_plan(calm_spray_plan):
    sample, frames, plan = calm_spray_plan
    assert "excellent_spray_window" in _types(derive_weather_alerts(sample, plan))
    frames[1]["operation"] = {
        "score": 0.0,
        "suitability": "unsafe",
        "limiting_factors": ["rain_present"],
    }
    assert "excellent_spray_window" not in _types(derive_weather_alerts(sample, plan))
    frames.pop()
    assert "excellent_spray_window" not in _types(derive_weather_alerts(sample, plan))
    assert "postpone_spray" in _types(derive_weather_alerts(dict(sample, precipitation_mm=5), plan))


@pytest.mark.parametrize("hour", [0, 1])
@pytest.mark.parametrize(
    "veto",
    [
        {"safe": False},
        {"safe": False, "score": 0.1, "suitability": "poor"},
        {"safe": False, "score": 1.0, "suitability": "recommended"},
    ],
)
def test_explicit_spray_veto_overrides_missing_or_conflicting_evidence(calm_spray_plan, hour, veto):
    from core.weather_signals import (
        SPRAY_UNSAFE,
        SPRAY_WINDOW_OPEN,
        spray_signals_from_operation_plan,
    )

    sample, frames, plan = calm_spray_plan
    frames[hour]["operation"] = veto
    assert "excellent_spray_window" not in _types(derive_weather_alerts(sample, plan))
    signals = spray_signals_from_operation_plan(plan)
    assert any(signal.signal_type == SPRAY_UNSAFE for signal in signals)
    assert not any(
        signal.signal_type == SPRAY_WINDOW_OPEN and signal.payload["hour_offset"] == hour
        for signal in signals
    )


@pytest.mark.parametrize(
    "case", ["nearest", "same", "gap", "duplicate", "malformed", "wrong_offset"]
)
def test_alert_requires_distinct_confirmed_hours(calm_spray_plan, case):
    from core.weather_signals import SPRAY_UNSAFE, spray_signals_from_operation_plan

    sample, frames, plan = calm_spray_plan
    frames[0]["weather_time"] = "2026-07-08T12:15"
    frames[1]["weather_time"] = "2026-07-08T13:00"
    assert "excellent_spray_window" in _types(derive_weather_alerts(sample, plan))
    if case == "duplicate":
        frames.append(dict(frames[0]))
    elif case in ("nearest", "wrong_offset"):
        frames[1]["sample"] = {
            "time_resolution": {
                "policy": "exact" if case == "wrong_offset" else "nearest",
                "delta_hours": 0,
                "requested_offset_hours": 4 if case == "wrong_offset" else 1,
            }
        }
    else:
        frames[1]["weather_time"] = {
            "gap": "2026-07-08T16:00",
            "same": "2026-07-08T12:00",
            "malformed": "unknown",
        }[case]
    assert "excellent_spray_window" not in _types(derive_weather_alerts(sample, plan))
    veto = next(s for s in spray_signals_from_operation_plan(plan) if s.signal_type == SPRAY_UNSAFE)
    assert veto.confidence_score == 0 and veto.payload["basis"] == "unconfirmed"


@pytest.mark.parametrize(
    "change",
    [
        "midnight",
        "missing_safe",
        "missing_decision",
        "bad_date",
        "overflow",
        "null_safe",
        "numeric_safe",
        "text_safe",
        "false_offset",
        "wrong_time",
        "wrong_operation",
        "frame_stale",
        "frame_time_unconfirmed",
        "shifted_anchor",
        "shifted_current",
        "invalid_anchor",
        "invalid_suitability",
        "invalid_status",
        "boolean_score",
        "padded_rain",
        "mixed_case_rain",
        "upper_unsafe",
        "padded_stale",
        "upper_unavailable",
        "malformed_cache",
        "service_unavailable",
        "text_factors",
        "numeric_factors",
        "malformed_factor",
        "bad_sample",
        "duplicate_plan",
        "unusable_frames",
        "different_zones",
    ],
)
def test_timed_spray_alert_signal_and_save_agree(calm_spray_plan, change):
    """A malformed second hour must never turn a save refusal into an excellent alert."""
    from api.weather_advice import _operation_plan_save_refusal
    from core.weather_signals import (
        SPRAY_UNSAFE,
        SPRAY_WINDOW_OPEN,
        spray_signals_from_operation_plan,
    )

    sample, frames, plan = calm_spray_plan
    for offset, stamp in enumerate(("2026-12-31T23:15", "2027-01-01T00:00")):
        frames[offset].update(
            time="now" if offset == 0 else "+1h",
            weather_time=stamp,
            sample=dict(
                time=stamp,
                time_resolution=dict(
                    policy="exact" if offset else "current",
                    requested_offset_hours=offset,
                    delta_hours=0,
                    anchor="2026-12-31T23:00" if offset else stamp,
                    target=stamp,
                    resolved=stamp,
                ),
            ),
        )
        frames[offset]["operation"].update(safe=True, operation="spraying")
    item = plan["operations"][0]
    item.update(recommended=True, best=frames[0])
    following = frames[1]
    decision = following["operation"]
    resolution = following["sample"]["time_resolution"]
    if change == "missing_safe":
        del decision["safe"]
    elif change == "missing_decision":
        following.pop("operation")
    elif change == "bad_date":
        resolution["target"] = "2027-02-30T00:00"
    elif change == "overflow":
        resolution["anchor"] = "9999-12-31T23:00"
    elif change in ("null_safe", "numeric_safe", "text_safe"):
        decision["safe"] = {"null_safe": None, "numeric_safe": 0, "text_safe": "false"}[change]
    elif change == "false_offset":
        frames.append({**following, "hour_offset": True})
    elif change == "wrong_time":
        following["time"] = "+3h"
    elif change == "wrong_operation":
        decision["operation"] = "harvesting"
    elif change in ("frame_stale", "frame_time_unconfirmed"):
        # A cached decision may retain the reason even after its safety flag changes.
        decision["limiting_factors"] = [change]
    elif change == "shifted_anchor":
        resolution["anchor"] = "2026-12-31T20:00"
    elif change == "shifted_current":
        frames[0]["sample"]["time_resolution"]["anchor"] = "2026-12-31T22:15"
    elif change == "invalid_anchor":
        resolution["anchor"] = None
    elif change in ("invalid_suitability", "invalid_status"):
        decision[change.removeprefix("invalid_")] = {}
    elif change == "boolean_score":
        frames[0]["operation"]["score"] = True
    elif change == "mixed_case_rain":
        decision["limiting_factors"] = ["Rain_Present"]
    elif change == "upper_unsafe":
        decision["suitability"] = "UNSAFE"
    elif change in ("padded_stale", "upper_unavailable", "malformed_cache", "service_unavailable"):
        following["cache_state"] = {
            "padded_stale": " stale_fallback ",
            "upper_unavailable": "UNAVAILABLE",
            "malformed_cache": [],
            "service_unavailable": "service_unavailable",
        }[change]
    elif change == "padded_rain":
        decision["limiting_factors"] = [" rain_present "]
    elif change in ("text_factors", "numeric_factors", "malformed_factor"):
        decision["limiting_factors"] = {
            "text_factors": "rain_present",
            "numeric_factors": 1,
            "malformed_factor": [{}],
        }[change]
    elif change == "bad_sample":
        following["sample"] = []
    elif change == "duplicate_plan":
        plan["operations"].append(dict(item))
    elif change == "unusable_frames":
        item["frames"] = 1
    elif change == "different_zones":
        following["weather_time"] = "2027-01-01T00:00Z"
        following.pop("sample")

    allowed = change == "midnight"
    signals = spray_signals_from_operation_plan(plan)
    assert {s.signal_type for s in signals} == {SPRAY_WINDOW_OPEN if allowed else SPRAY_UNSAFE}
    if not allowed:
        assert signals[0].payload["basis"] == "unconfirmed"
    assert ("excellent_spray_window" in _types(derive_weather_alerts(sample, plan))) is allowed
    assert (_operation_plan_save_refusal(item, plan=plan) is None) is allowed
