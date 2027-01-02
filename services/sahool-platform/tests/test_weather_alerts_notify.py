"""جسر تنبيهات الطقس → نظام الإشعارات: POST /api/v1/weather/alerts/notify.

يحوّل التنبيهات المشتقّة إلى صفوف ``alerts`` + حدث ``ALERT_CREATED`` (يلتقطه وكيل
الإشعارات). هنا نختبر المنطق النقيّ (الترشيح/التحويل) + تعاقُد سطح الـAPI (POST + مصادقة)
بلا قاعدة بيانات حيّة.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

_CORE = os.path.join(os.path.dirname(__file__), "..")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)


def _alerts(*sev: str) -> list[dict]:
    return [
        {"type": f"t{i}", "severity": s, "title_ar": f"عنوان {i}", "detail_ar": f"شرح {i}"}
        for i, s in enumerate(sev)
    ]


def test_filter_keeps_warning_and_above_by_default():
    from api.routers.weather import weather_alert_rows_to_persist

    rows = weather_alert_rows_to_persist(_alerts("info", "warning", "critical"))
    sevs = {r["severity"] for r in rows}
    assert sevs == {"warning", "critical"}  # info مُستبعَد افتراضيّاً


def test_every_derived_alert_is_stored_under_a_type_the_table_accepts():
    """The table refused ``weather_frost`` and its like: the route answered 503 to every alert."""
    import re
    from pathlib import Path

    from api.routers.weather import weather_alert_rows_to_persist
    from api.weather_alerts import derive_weather_alerts

    v36 = (Path(_CORE).resolve().parents[1] / "migrations/v36_alerts.sql").read_text(
        encoding="utf-8"
    )
    accepted = set(re.findall(r"'([a-z_]+)'", v36[v36.index("low_moisture") - 1 :][:400]))
    storm = {"wind_speed_10m_kmh": 90, "precipitation_mm": 60, "relative_humidity_2m_pct": 95}
    seen = {}
    for temp in (-6.0, 48.0):
        derived = derive_weather_alerts({"temperature_2m_c": temp, **storm})
        rows = weather_alert_rows_to_persist(derived, "info")
        assert len(rows) == len(derived) > 1
        seen |= {a["type"]: r["alert_type"] for a, r in zip(derived, rows, strict=True)}
    assert set(seen.values()) <= accepted
    assert (seen["frost"], seen["heat_wave"]) == ("frost_risk", "heat_stress")


@pytest.mark.parametrize(
    ("told", "active", "nothing_new"),
    [
        (("frost_risk", "critical", "ص"), [("frost_risk", "warning", "ص")], False),
        (("frost_risk", "critical", "ص"), [("frost_risk", "critical", "ق")], True),
        (("frost_risk", "warning", "ص"), [("frost_risk", "critical", "ص")], True),
        (("frost_risk", "warning", "ص"), [("heat_stress", "critical", "ص")], False),
        (("other", "warning", "رياح"), [("other", "critical", "مطر")], False),
        (("other", "warning", "رياح"), [("other", "warning", "رياح")], True),
        (
            ("frost_risk", "critical", "ص"),
            [("frost_risk", "critical", "ص"), ("frost_risk", "warning", "ص")],
            True,
        ),
        (("frost_risk", "info", "ص"), [], False),
    ],
)
def test_a_warning_does_not_hold_back_the_critical_alert_that_follows(told, active, nothing_new):
    from api.alert_rules import says_nothing_new

    assert says_nothing_new(told, active) is nothing_new


def test_filter_critical_only():
    from api.routers.weather import weather_alert_rows_to_persist

    rows = weather_alert_rows_to_persist(
        _alerts("info", "warning", "critical"), min_severity="critical"
    )
    assert [r["severity"] for r in rows] == ["critical"]


def test_message_ar_falls_back_to_title_when_no_detail():
    from api.routers.weather import weather_alert_rows_to_persist

    rows = weather_alert_rows_to_persist([{"type": "x", "severity": "critical", "title_ar": "حرج"}])
    assert rows[0]["message_ar"] == "حرج"  # لا detail_ar ⇒ يقع على العنوان (لا None)


def test_empty_when_nothing_meets_severity():
    from api.routers.weather import weather_alert_rows_to_persist

    assert weather_alert_rows_to_persist(_alerts("info", "info")) == []


def test_notify_endpoint_registered_as_authenticated_post():
    """النقطة مُعرَّفة POST على راوتر الطقس (تعاقُد سطح الـAPI)."""
    pytest.importorskip("fastapi")
    try:
        from api.routers import weather as w
    except ModuleNotFoundError as e:  # تبعيّات المنصّة غائبة محلّيّاً
        pytest.skip(f"platform deps missing: {e}")
    by_path: dict[str, set[str]] = {}
    for r in w.router.routes:
        p = getattr(r, "path", None)
        if p:
            by_path.setdefault(p, set()).update(getattr(r, "methods", set()) or set())
    assert "/api/v1/weather/alerts/notify" in by_path
    assert "POST" in by_path["/api/v1/weather/alerts/notify"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["severity", "field", "tenant", "actor", "coordinates"])
async def test_stale_weather_review_refused_before_writing(monkeypatch, change):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.routers import weather

    user = SimpleNamespace(tenant_id="tenant", user_id="actor")
    sample = {"type": "heat", "severity": "warning"}
    monkeypatch.setattr(weather, "weather_operation_plan", AsyncMock(return_value={}))
    monkeypatch.setattr(
        weather, "_get_weather_sample_cached", AsyncMock(return_value=({}, "", 0, None))
    )
    monkeypatch.setattr(weather, "derive_weather_alerts", lambda *_: [sample.copy()])
    request = weather.WeatherAlertsNotifyRequest(field_id="A", lat=15, lon=44, dry_run=True)
    preview = await weather.weather_alerts_notify(request, user)
    assert preview["would_notify"] and preview["created"] is False
    request.expected_preview_digest = preview["preview_digest"]
    request.dry_run = False
    if change == "severity":
        sample["severity"] = "critical"
    if change == "field":
        request.field_id = "B"
    if change == "tenant":
        user.tenant_id = "other"
    if change == "actor":
        user.user_id = "other"
    if change == "coordinates":
        request.lat = 16
    with pytest.raises(weather.HTTPException) as exc:
        await weather.weather_alerts_notify(request, user)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["humidity", "observed", "provider", "model_version", "frame", "stale"]
)
async def test_weather_review_binds_evidence_even_when_text_is_identical(monkeypatch, change):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.routers import weather

    user = SimpleNamespace(tenant_id="tenant", user_id="actor")
    sample = {"relative_humidity_2m_pct": 45, "temperature_2m_c": 42, "time": "2027-01-01T12:00"}
    frame = {"cache_state": "refreshed", "cache_age_s": 0, "hour_offset": 0}
    plan = {
        "source": "owner",
        "model_version": "v1",
        "operations": [{"operation": "spraying", "frames": [frame]}],
    }
    monkeypatch.setattr(weather, "weather_operation_plan", AsyncMock(return_value=plan))
    read = AsyncMock(return_value=(sample, "refreshed", 0, None))
    monkeypatch.setattr(weather, "_get_weather_sample_cached", read)
    req = weather.WeatherAlertsNotifyRequest(field_id="A", lat=15, lon=44, dry_run=True)
    preview = await weather.weather_alerts_notify(req, user)
    assert preview["would_notify"]
    frame.update(cache_age_s=10, cache_state="fresh")
    read.return_value = sample, "fresh", 10, None
    assert await weather.weather_alerts_notify(req, user) == preview
    if change == "humidity":
        sample["relative_humidity_2m_pct"] += 1
    elif change == "observed":
        sample["time"] = "2027-01-01T13:00"
    elif change == "provider":
        plan["source"] = "other"
    elif change == "model_version":
        plan["model_version"] = "v2"
    elif change == "frame":
        frame["hour_offset"] = 1
    else:
        read.return_value = sample, "stale_fallback", 10, "timeout"
    updated = await weather.weather_alerts_notify(req, user)
    assert updated["would_notify"] == preview["would_notify"]
    assert updated["preview_digest"] != preview["preview_digest"]
    req.expected_preview_digest = preview["preview_digest"]
    req.dry_run = False
    with pytest.raises(weather.HTTPException) as exc:
        await weather.weather_alerts_notify(req, user)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("reviewed", [True, False])
async def test_notification_event_carries_only_verified_review_digest(monkeypatch, reviewed):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import farm_scope, platform_runtime
    from api.routers import weather

    conn = AsyncMock()

    @asynccontextmanager
    async def transaction(user):
        yield conn

    user = SimpleNamespace(tenant_id="tenant", user_id="actor")
    sample = {"temperature_2m_c": 42}
    monkeypatch.setattr(weather, "weather_operation_plan", AsyncMock(return_value={}))
    monkeypatch.setattr(
        weather, "_get_weather_sample_cached", AsyncMock(return_value=(sample, "fresh", 0, None))
    )
    monkeypatch.setattr(platform_runtime, "tenant_connection", transaction)
    monkeypatch.setattr(platform_runtime, "_active_alerts", AsyncMock(return_value=[]))
    monkeypatch.setattr(platform_runtime, "_assert_field_in_tenant", AsyncMock())
    monkeypatch.setattr(farm_scope, "refuse_ungranted_field", AsyncMock())
    emit = AsyncMock(return_value=True)
    monkeypatch.setattr(platform_runtime, "_emit_domain_event", emit)
    req = weather.WeatherAlertsNotifyRequest(
        field_id="A", lat=15, lon=44, dry_run=True, min_severity="critical"
    )
    digest = (await weather.weather_alerts_notify(req, user))["preview_digest"]
    conn.execute.assert_not_awaited()
    req.dry_run = False
    if reviewed:
        req.expected_preview_digest = digest
    result = await weather.weather_alerts_notify(req, user)
    assert result["notified"] == 1
    emit.assert_awaited_once()
    args = emit.await_args.args
    assert args[2:5] == ("ALERT_CREATED", "alert", result["alerts"][0]["alert_id"])
    assert args[5].get("preview_digest") == (digest if reviewed else None)
    assert "sample" not in args[5] and "plan" not in args[5]
