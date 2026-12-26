"""اختبار إغلاق ETc-dual الكنسيّ خلف feature flag (default off) — مستوى الإسقاط.

يقفل دالّة `_apply_canonical_etc_dual` (التي يستدعيها recompute_field_state على كتلة
`water`): العلم OFF ⇒ single_kc بلا تغيير (سلوك محفوظ)؛ ON + مدخلات ⇒ dual_kc بنفس ET0
الكنسيّ (et0_override) والملوحة غير مطبّقة (H5) وde_mm معلَن كافتراض؛ ON + نقص ⇒ single_kc +
سبب التعطيل. لا قاعدة بيانات — اختبار الدالّة النقيّة بمدخلات صريحة.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

try:
    from api.field_state_projection import _apply_canonical_etc_dual
    from core.season_phenology import resolve_crop_id
except Exception:  # noqa: BLE001 — تبعيّات المنصّة غير متوفّرة (بيئة Unit Tests الأدنى)
    pytest.skip("platform/api deps unavailable", allow_module_level=True)

_FLAG = "FEATURE_CANONICAL_ETC_DUAL"

# Cached payload has a 10 m maximum, not the documented 2 m daily mean needed
# by Ke. Positive dual tests inject an explicit WeatherDay at the adapter seam.
_PAYLOAD = {
    "daily": {
        "temperature_2m_max": [34.0],
        "temperature_2m_min": [18.0],
        "relative_humidity_2m_mean": [30.0],
        "wind_speed_10m_max": [3.0],
        "shortwave_radiation_sum": [25.0],
    }
}


def _base_water() -> dict:
    """كتلة water مفردة (نظير canonical_water): single ETc الأساس."""
    return {
        "et0_mm": 7.5,
        "etc_mm": 6.0,
        "etc_demand_class": "medium",
        "kc": 0.8,
        "source": "field_state.canonical",
    }


def _crop_id():
    return resolve_crop_id("قمح")  # → "wheat" (بطاقة موجودة)


def _documented_weatherday(monkeypatch):
    from api import field_state_projection as projection
    from core.engines.fao56 import WeatherDay

    wd = WeatherDay(
        temp_max_c=34.0,
        temp_min_c=18.0,
        humidity_pct=30.0,
        wind_speed_m_s=2.0,  # explicit daily mean at 2 m, not the raw 10 m max
        solar_radiation_mj_m2=25.0,
        latitude_deg=15.5,
        elevation_m=2000.0,
        day_of_year=180,
    )
    monkeypatch.setattr(projection, "_weatherday_from_payload", lambda *_: wd)


def test_flag_off_keeps_single(monkeypatch):
    """العلم OFF (افتراضيّ) ⇒ single_kc بلا تغيير لـetc_mm (سلوك محفوظ)."""
    monkeypatch.delenv(_FLAG, raising=False)
    w = _base_water()
    _apply_canonical_etc_dual(w, _crop_id(), 60, 7.5, _PAYLOAD, 15.5, 0.6)
    assert w["etc_source"] == "single_kc"
    assert w["etc_mm"] == 6.0  # لم يتغيّر
    assert "etc_dual_mm" not in w


def test_flag_on_full_inputs_uses_dual(monkeypatch):
    """العلم ON + مدخلات كاملة ⇒ dual_kc؛ etc=dual بنفس ET0 الكنسيّ؛ assumptions مُعلَنة."""
    monkeypatch.setenv(_FLAG, "1")
    _documented_weatherday(monkeypatch)
    w = _base_water()
    _apply_canonical_etc_dual(w, _crop_id(), 60, 7.5, _PAYLOAD, 15.5, 0.6)
    assert w["etc_source"] == "dual_kc"
    assert "etc_dual_mm" in w and "etc_single_mm" in w
    assert w["etc_mm"] == w["etc_dual_mm"]  # التبديل (نمط المستخدم)
    assert w["et0_mm"] == 7.5  # ET0 الكنسيّ لم يتغيّر (مصدر واحد)
    assert "kcb" in w and "ke" in w
    # الملوحة غير مطبّقة + de معلَن كافتراض (صدق)
    assert "salinity_disabled_by_default" in w["dual_assumptions"]
    assert "surface_depletion_untracked_assumed_zero" in w["dual_assumptions"]


def test_flag_on_no_weather_falls_back_single(monkeypatch):
    """العلم ON لكن طقس غائب ⇒ تراجع single_kc + سبب معلَن (لا تلفيق)."""
    monkeypatch.setenv(_FLAG, "1")
    w = _base_water()
    _apply_canonical_etc_dual(w, _crop_id(), 60, 7.5, None, 15.5, 0.6)
    assert w["etc_source"] == "single_kc"
    assert w["etc_disabled_reason"] == "dual_inputs_unavailable"
    assert w["etc_mm"] == 6.0


def test_flag_on_partial_weather_falls_back_single(monkeypatch):
    """العلم ON + طقس ناقص (لا wind/rh) ⇒ تراجع single (Ke غير موثوق)."""
    monkeypatch.setenv(_FLAG, "1")
    w = _base_water()
    partial = {"daily": {"temperature_2m_max": [34.0], "temperature_2m_min": [18.0]}}
    _apply_canonical_etc_dual(w, _crop_id(), 60, 7.5, partial, 15.5, 0.6)
    assert w["etc_source"] == "single_kc"
    assert w["etc_disabled_reason"] == "dual_inputs_unavailable"


def test_flag_on_no_crop_falls_back_single(monkeypatch):
    """العلم ON لكن لا أساس (crop_id None) ⇒ single_kc + سبب التعطيل."""
    monkeypatch.setenv(_FLAG, "1")
    w = _base_water()
    _apply_canonical_etc_dual(w, None, 60, 7.5, _PAYLOAD, 15.5, 0.6)
    assert w["etc_source"] == "single_kc"
    assert w["etc_disabled_reason"] == "dual_inputs_unavailable"


def test_flag_on_no_ndvi_still_dual_age_based(monkeypatch):
    """العلم ON + لا NDVI ⇒ dual يتدرّج إلى Kcb من العمر (لا فشل، assumption مُعلَن)."""
    monkeypatch.setenv(_FLAG, "1")
    _documented_weatherday(monkeypatch)
    w = _base_water()
    _apply_canonical_etc_dual(w, _crop_id(), 60, 7.5, _PAYLOAD, 15.5, None)
    assert w["etc_source"] == "dual_kc"
    assert "etc_dual_mm" in w


def test_raw_ten_metre_wind_max_cannot_enable_dual_kc(monkeypatch):
    from api.field_state_projection import _weatherday_from_payload

    monkeypatch.setenv(_FLAG, "1")
    assert _weatherday_from_payload(_PAYLOAD, 15.5, 180) is None
    w = _base_water()
    _apply_canonical_etc_dual(w, _crop_id(), 60, 7.5, _PAYLOAD, 15.5, 0.6)
    assert w["etc_source"] == "single_kc"
    assert w["etc_disabled_reason"] == "dual_inputs_unavailable"
    assert w["etc_mm"] == 6.0
    assert "etc_dual_mm" not in w


@pytest.mark.asyncio
async def test_dual_uses_dated_forecast_and_reference_et0(monkeypatch):
    from datetime import date

    from api import weather_service_client
    from api.field_state_projection import _dual_weather_inputs

    day = {
        "date": "2026-06-29",
        "temp_max_c": 34.0,
        "temp_min_c": 18.0,
        "rh_mean_pct": 30.0,
        "wind_mean_10m_ms": 4.0,
        "wind_max_ms": 15.0,
        "solar_radiation_mj_m2": 25.0,
    }

    async def forecast(lat, lon, *, days):
        assert (lat, lon, days) == (15.5, 44.0, 1)
        return {"days": [{**day, "date": "2026-06-28"}, day]}

    async def et0(**kwargs):
        assert kwargs["wind_2m_ms"] == pytest.approx(2.992, abs=0.002)
        assert kwargs["day_of_year"] == 180
        assert kwargs["elevation_m"] == 1200.0
        assert kwargs["tenant_id"] == "tenant-a"
        return {"et0_mm": 7.5, "method": "fao56_penman_monteith", "quality_status": "validated"}

    monkeypatch.setattr(weather_service_client, "get_weather_forecast", forecast)
    monkeypatch.setattr(weather_service_client, "get_et0_product", et0)
    monkeypatch.setenv(_FLAG, "1")
    payload, et0_mm = await _dual_weather_inputs(
        15.5, 44.0, 1200, as_of=date(2026, 6, 29), tenant_id="tenant-a"
    )
    assert payload == day
    w = _base_water()
    _apply_canonical_etc_dual(w, _crop_id(), 60, et0_mm, payload, 15.5, 0.6)
    assert w["etc_source"] == "dual_kc"
    assert w["etc_mm"] == w["etc_dual_mm"]
    assert await _dual_weather_inputs(
        15.5, 44.0, 1200, as_of=date(2026, 6, 30), tenant_id="tenant-a"
    ) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "product",
    [
        # Missing elevation: weather-service computes PM at sea level and marks it degraded.
        {"et0_mm": 7.9, "method": "fao56_penman_monteith", "quality_status": "degraded"},
        {"et0_mm": 6.1, "method": "hargreaves_fallback", "quality_status": "degraded"},
        {"et0_mm": 7.5},  # undeclared quality counts as degraded
        {"et0_mm": float("nan"), "method": "fao56_penman_monteith", "quality_status": "validated"},
    ],
)
async def test_dual_rejects_a_numeric_et0_that_is_not_reference(monkeypatch, product):
    """Devin #1766: a degraded ET0 with a number used to feed dual Kc instead of the
    single-Kc fallback."""
    from datetime import date

    from api import weather_service_client
    from api.field_state_projection import _dual_weather_inputs

    day = {
        "date": "2026-06-29",
        "temp_max_c": 34.0,
        "temp_min_c": 18.0,
        "rh_mean_pct": 30.0,
        "wind_mean_10m_ms": 4.0,
        "solar_radiation_mj_m2": 25.0,
    }

    async def forecast(lat, lon, *, days):
        return {"days": [day]}

    async def et0(**kwargs):
        return product

    monkeypatch.setattr(weather_service_client, "get_weather_forecast", forecast)
    monkeypatch.setattr(weather_service_client, "get_et0_product", et0)
    assert await _dual_weather_inputs(
        15.5, 44.0, None, as_of=date(2026, 6, 29), tenant_id="tenant-a"
    ) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age", "mean", "expected"),
    [
        (0, 0.62, 0.62),
        (14, 0.62, 0.62),
        (15, 0.62, None),
        (40, 0.85, None),
        (-1, 0.62, None),
        (None, 0.62, None),
        (0, None, None),
        (0, 0.0, 0.0),
    ],
    ids=["current", "boundary", "expired", "old-season", "future", "undated", "absent", "zero"],
)
async def test_projection_dual_uses_observation_age_not_latest_scene(monkeypatch, age, mean, expected):
    """The projection must feed only current NDVI to the existing dual engine."""
    from datetime import date, timedelta

    from api import field_state_projection as projection

    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 26)

    today = FixedDate.today()
    observed = today - timedelta(days=age) if age is not None else None
    freshness = {
        "last_image_date": today,
        "ndvi_mean": mean,
        "ndvi_date": observed,
        "latest_soil_sampled_on": None,
        "weather_age_hours": 1.0,
    }

    async def gather(conn, field_id):
        assert field_id == "pivot-a"
        return freshness.copy()

    class SyntheticOwner:
        async def fetchval(self, sql, *args):
            assert "SELECT tenant_id FROM fields" in sql
            return "tenant-a"

        async def fetchrow(self, sql, *args):
            if "SELECT crop, planting_date" in sql:
                return {
                    "crop": "قمح",
                    "planting_date": today - timedelta(days=60),
                    "lat": 15.5,
                    "lon": 44.0,
                    "elevation_m": 1200.0,
                }
            return None

    async def dual_weather(*args, **kwargs):
        assert kwargs["tenant_id"] == "tenant-a"
        return _PAYLOAD, 7.5

    monkeypatch.setattr(projection, "date", FixedDate)
    monkeypatch.setattr(projection, "gather_field_freshness", gather)
    monkeypatch.setattr(projection, "_dual_weather_inputs", dual_weather)
    monkeypatch.setattr(
        projection, "_compose_agronomic", lambda *a, **kw: {"operational_truths": {}}
    )
    monkeypatch.setattr(projection, "canonical_water", lambda _: _base_water())
    monkeypatch.setenv(_FLAG, "1")
    _documented_weatherday(monkeypatch)

    result = await projection.recompute_field_state(SyntheticOwner(), "pivot-a", persist=False)
    state = result["state"]
    water = state["water"]
    reference = _base_water()
    _apply_canonical_etc_dual(
        reference, _crop_id(), 60, 7.5, _PAYLOAD, 15.5, expected,
        day_of_year=today.timetuple().tm_yday,
    )
    assert water["etc_source"] == reference["etc_source"] == "dual_kc"
    for key in ("kcb", "ke", "etc_mm", "dual_assumptions"):
        assert water[key] == reference[key]
    assert state["remote_sensing"]["ndvi_mean"] == mean
    assert state["remote_sensing"]["ndvi_date"] == (
        observed.isoformat() if observed is not None else None
    )
