"""
api/field_state_projection.py — إسقاط الحالة القانونيّة الموحّدة (Phase 2)

يرفع بوّابة القراءة (field_state_gateway) إلى **read model مُخزَّن** (جدول
field_state، هجرة v53): يُعيد الحساب من المصادر القانونيّة ثمّ يحفظ النتيجة
(UPSERT) كي يقرأها كلّ المستهلكين (التوصيات/التنبيهات/guardrails) بسرعة وبتدقيق.

ما يفعله (وما لا يفعله — صدق):
  ✓ يجمع المدخلات من قاعدة المنصّة (نفس مصادر البوّابة) ضمن tenant_connection (RLS).
  ✓ يركّب الحالة عبر resolve_field_state (لا يكرّر التركيب).
  ✓ يحفظ الإسقاط (UPSERT) ويُرجِع changed=هل تبدّلت الصلاحيّة/نمط التنفيذ — كي
    يقرّر المتّصِل إصدار حدث field.state_changed (لا حدث على كلّ قراءة).
  ✗ لا منطق أحداث هنا (لتفادي دورة استيراد مع main) — الإصدار في المتّصِل.
  ✗ لا يختلق مدخلات: غياب المصدر ⇒ None ⇒ resolve_field_state يعلن INSUFFICIENT.

يُستدعى دائماً ضمن tenant_connection (app.current_tenant مضبوط) — UPSERT يمرّ
سياسة عزل المستأجِر (tenant_id = المستأجِر الحاليّ).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, date, datetime

from core.salinity_policy import critical_beside, critical_ece_ar, ece_label, surface_evidence_ar

from shared.agronomy.crop_salinity import LEACHING_CHECKS_AR

from .boundary_confidence import CONFIDENCE_REVIEW_THRESHOLD
from .canonical_boundary import canonical_boundary
from .canonical_spectral_state import resolve_canonical_spectral_state
from .canonical_water import canonical_water
from .canonical_water_stress import (
    SPECTRAL_MAX_AGE_DAYS,
    canonical_water_stress,
    stale_ledger_water_stress,
    water_stress_spectral_inputs,
)
from .evidence_policy import current_ndvi
from .feature_registry import is_enabled
from .field_operational_state import resolve_field_state
from .field_readiness import compute_field_readiness
from .field_state_gateway import _days_since, build_state_inputs
from .irrigation_state_guard import water_ledger_row_freshness
from .water_ledger_compute import last_entry_day

# علم تصعيد الإجهاد المائيّ (D2b) — default OFF (قرار المستخدم 2026-06-23): مراقبة
# ميدانيّة قبل تغيير القرار الإنتاجيّ. ليس علم راوتر ⇒ لا يُسجَّل في feature_registry.
_WATER_STRESS_ESCALATION_FLAG = "FEATURE_WATER_STRESS_ESCALATION"

# علم ETc-dual في الحالة الكنسيّة — default OFF (إطار implemented-but-off-by-default):
# عند التفعيل تُحسب ETc بالنهج المزدوج (Kcb·Ks+Ke)·ET0 بدل single (Kc·ET0). ليس علم راوتر.
_CANONICAL_ETC_DUAL_FLAG = "FEATURE_CANONICAL_ETC_DUAL"

# علم الملوحة الكنسيّة (H5-residual) — default OFF (إطار implemented-but-off-by-default):
# الملوحة **قرار إدخال** (لا تُفعَّل ضمنيّاً). OFF ⇒ كتلة salinity مُعلِنة التعطيل صراحةً؛
# ON + تحليل EC موثوق ⇒ قرار تفعيل من جودة البيانات (core/salinity_policy) + Ks فعليّة. ليس علم راوتر.
_CANONICAL_SALINITY_FLAG = "FEATURE_CANONICAL_SALINITY"

# علم عتبات NDVI (C5) — default OFF: NDVI معلوماتيّ لا يحكم الصلاحيّة ما لم تُفعَّل عتبات
# **معايَرة ميدانيّاً** (غير موجودة بعد). OFF ⇒ تُعلَن insufficient_field_calibration صراحةً.
_APPLY_NDVI_THRESHOLDS_FLAG = "APPLY_NDVI_THRESHOLDS"

logger = logging.getLogger("sahool.field_state")


def _derive_alerts_from_state(state: dict) -> list[dict]:
    """يشتقّ تنبيهات صادقة (للعرض فقط) من dict الحالة القانونيّة الموحّدة.

    دالّة نقيّة بلا I/O (قابلة للاختبار بلا قاعدة): تقرأ الحقائق الزراعيّة من
    agronomic.operational_truths + نمط التنفيذ، فتشتقّ تنبيهات بسيطة لا تُلفِّق:
      • salinity_class == "critical" ⇒ تنبيه critical «ملوحة تربة حرجة».
      • execution_mode في (blocked, human_review) ⇒ تنبيه warning «القرار يحتاج مراجعة».
    صدق: غياب الحقائق ⇒ قائمة فارغة (لا تنبيه مُلفَّق). لا تُكتب في جدول alerts.
    كلّ تنبيه يحمل source="canonical_field_state" (مصدر الاشتقاق صريح للتدقيق).
    """
    if not isinstance(state, dict):
        return []
    alerts: list[dict] = []
    # تحصين: أيّ مستوى متداخل غير قاموس (list/str) لا يكسر الاشتقاق (fail-safe).
    _agro = state.get("agronomic")
    truths = _agro.get("operational_truths") if isinstance(_agro, dict) else None
    if not isinstance(truths, dict):
        truths = {}

    if truths.get("salinity_class") == "critical":
        alerts.append(
            {
                "alert_type": "salinity_critical",
                "severity": "critical",
                "title_ar": "ملوحة تربة حرجة",
                "message_ar": (
                    "الحالة القانونيّة الموحّدة تُظهر ملوحة تربة حرجة — راجع مختصّاً وتجنّب "
                    f"الريّ المالح. {LEACHING_CHECKS_AR}."
                ),
                "source": "canonical_field_state",
            }
        )

    _soil_lab = state.get("soil_lab")
    if (
        truths.get("salinity_class") != "critical"
        and isinstance(_soil_lab, dict)
        and _soil_lab.get("critical_ece")
    ):
        # Same rule as the escalation: a critical ECe is not dropped because it lies below the
        # surface, because it is old or because a newer EC was measured on another extract.
        alerts.append(
            {
                "alert_type": "salinity_critical",
                "severity": "critical",
                "title_ar": "ملوحة تربة حرجة خارج قياس السطح الحاليّ",
                "message_ar": critical_ece_ar(_soil_lab["critical_ece"]),
                "source": "canonical_field_state",
            }
        )

    if isinstance(_soil_lab, dict):
        asked = surface_evidence_ar(_soil_lab.get("surface_status"), _soil_lab.get("ece_layers"))
        if asked:
            alerts.append(
                {
                    "alert_type": "salinity_evidence_incomplete",
                    "severity": "warning",
                    "title_ar": "أدلّة ملوحة التربة ناقصة",
                    "message_ar": asked,
                    "source": "canonical_field_state",
                }
            )

    if state.get("execution_mode") in ("blocked", "human_review"):
        alerts.append(
            {
                "alert_type": "human_review_required",
                "severity": "warning",
                "title_ar": "القرار يحتاج مراجعة بشريّة",
                "message_ar": (
                    "نمط تنفيذ الحالة القانونيّة الموحّدة ليس تلقائيّاً — يلزم تأكيد "
                    "المهندس/المزارع قبل التنفيذ."
                ),
                "source": "canonical_field_state",
            }
        )

    return alerts


async def gather_field_freshness(conn, field_id: str) -> dict:
    """يقرأ مصادر النضارة القانونيّة للحقل من قاعدة المنصّة.

    يُرجِع {last_image_date, latest_soil_sampled_on, weather_age_hours, weather_quality_status, ndvi_mean,
    ndvi_date, soil_ec, soil_lab_source, soil_ec_result_id, soil_ec_other_extract,
    soil_sampled_on_source} — أيّ مصدر غائب يكون None (يدع resolve_field_state يعلن «بيانات
    ناقصة» بصدق، وتُعلَن قيمة NDVI غير متاحة بدل رقم مُلفَّق).
    """
    # نضارة الصورة (عمود قديم دائم الوجود) — استعلام أساسيّ لا يفشل.
    last_image_date = await conn.fetchval(
        "SELECT last_image_date FROM imagery_automation_fields WHERE field_id = $1",
        field_id,
    )
    # Stage D: قيمة NDVI الحقيقيّة (أعمدة v54) — داخل SAVEPOINT كي لا يكسر فشلُها
    # (UndefinedColumn قبل تطبيق v54 في نشر متدرّج) المعاملةَ الخارجيّة ⇒ تراجع رشيق
    # إلى لا-قيمة (fail-safe، صدق: NULL لا رقم مُلفَّق).
    ndvi_mean = None
    ndvi_date = None
    try:
        async with conn.transaction():  # SAVEPOINT
            row = await conn.fetchrow(
                "SELECT last_ndvi_mean, last_ndvi_date "
                "FROM imagery_automation_fields WHERE field_id = $1",
                field_id,
            )
            if row:
                ndvi_mean = row["last_ndvi_mean"]
                ndvi_date = row["last_ndvi_date"]
    except Exception:  # noqa: BLE001 — v54 غير مطبّقة بعد ⇒ تخطٍّ آمن
        ndvi_mean = None
        ndvi_date = None
    # D2b: NDMI/MSI (أعمدة v99) — SAVEPOINT منفصل عن NDVI كي لا يُسقِط فشلُ v99 (نشر
    # متدرّج) قيمةَ NDVI أيضاً. تراجع رشيق إلى None (صدق: NULL لا رقم مُلفَّق).
    ndmi_mean = None
    msi_mean = None
    ndmi_date = None
    msi_date = None
    try:
        async with conn.transaction():  # SAVEPOINT
            srow = await conn.fetchrow(
                "SELECT last_ndmi_mean, last_msi_mean, last_ndmi_date, last_msi_date "
                "FROM imagery_automation_fields WHERE field_id = $1",
                field_id,
            )
            if srow:
                ndmi_mean = srow["last_ndmi_mean"]
                msi_mean = srow["last_msi_mean"]
                # تاريخا الاكتساب — لسياسة التوافق الزمنيّ في canonical_water_stress
                # (لا يُدمَج NDMI+MSI من تاريخَين متباعدَين).
                ndmi_date = srow["last_ndmi_date"]
                msi_date = srow["last_msi_date"]
    except Exception:  # noqa: BLE001 — v99 غير مطبّقة بعد ⇒ تخطٍّ آمن
        ndmi_mean = None
        msi_mean = None
        ndmi_date = None
        msi_date = None
    # آخر تحليل تربة معتمَد يعطي نضارة التربة العامّة (sampled_on). W1-03: المخزن القانونيّ
    # soil_lab_results أوّلاً، وsoil_lab_tests القديم احتياطاً موسوماً — عبر lab_store وحده.
    # EC (ECe) is read per analyte and per depth with the rule every salinity reader shares
    # (soil_ece_evidence): the surface's own current ECe, else unknown; a newer sample with no EC
    # (pH-only, texture-only, ...) neither hides an older ECe nor refreshes salinity age.
    from api.lab_store import latest_approved_soil_analysis, soil_ece_evidence

    soil = await latest_approved_soil_analysis(conn, field_id=field_id)
    soil_sampled_on = soil["sampled_on"] if soil else None
    ece_evidence = await soil_ece_evidence(conn, field_id=field_id)
    ece = ece_evidence["ece"]
    other_extract = ece_evidence["newer_other_extract"]
    prior_ece = ece_evidence["prior_ece"]
    soil_ec = ece["value"] if ece else None
    # R-DX02: weather age counts from the older of the fetch and the reading's own observation
    # instant (``data_json.observed_at_epoch``, written by ``WeatherAutomation.refresh_all``).
    # Counting from ``fetched_at`` alone let a re-fetch of an old reading read as fresh.
    # LEAST skips NULL, so a row without a usable epoch keeps the fetch age; the nested CASE
    # keeps a malformed value from ever raising (the type is checked before the cast).
    # v309: the cell's cache is shared between the tenants registered in it, so a fetch made
    # before this field's own registration (one another tenant's row caused) does not count.
    weather_age_hours = await conn.fetchval(
        "SELECT EXTRACT(EPOCH FROM (NOW() - LEAST(c.fetched_at, "
        "CASE WHEN jsonb_typeof(c.data_json->'observed_at_epoch') = 'number' THEN "
        "CASE WHEN (c.data_json->>'observed_at_epoch')::numeric BETWEEN 0 AND 32503680000 "
        "THEN to_timestamp((c.data_json->>'observed_at_epoch')::float8) END END))) / 3600.0 "
        "FROM weather_automation_cache c "
        "JOIN weather_automation_locations l ON l.location_key = c.location_key "
        "WHERE l.field_id = $1 AND c.fetched_at IS NOT NULL "
        "AND (l.registered_at IS NULL OR c.fetched_at >= l.registered_at) "
        "ORDER BY c.fetched_at DESC LIMIT 1",
        field_id,
    )
    # The weather owner's quality declaration on the same row (absent on rows written before
    # it was carried). Only a declared string counts.
    weather_quality = await conn.fetchval(
        "SELECT c.data_json->>'quality_status' "
        "FROM weather_automation_cache c "
        "JOIN weather_automation_locations l ON l.location_key = c.location_key "
        "WHERE l.field_id = $1 AND c.fetched_at IS NOT NULL "
        "AND (l.registered_at IS NULL OR c.fetched_at >= l.registered_at) "
        "ORDER BY c.fetched_at DESC LIMIT 1",
        field_id,
    )
    return {
        "last_image_date": last_image_date,
        "latest_soil_sampled_on": soil_sampled_on,
        "weather_age_hours": float(weather_age_hours) if weather_age_hours is not None else None,
        "weather_quality_status": weather_quality if isinstance(weather_quality, str) else None,
        "ndvi_mean": float(ndvi_mean) if ndvi_mean is not None else None,
        "ndvi_date": ndvi_date,
        "ndmi_mean": float(ndmi_mean) if ndmi_mean is not None else None,
        "msi_mean": float(msi_mean) if msi_mean is not None else None,
        "ndmi_date": ndmi_date,
        "msi_date": msi_date,
        "soil_ec": soil_ec,
        "soil_lab_source": soil["source"] if soil else None,
        "soil_ec_source": ece["source"] if ece else None,
        "soil_ec_result_id": ece["result_id"] if ece else None,
        "soil_ec_evidence_ref": ece["evidence_ref"] if ece else None,
        # Salinity age comes from the ECe's own sample, never from a newer sample without EC.
        "soil_ec_sampled_on": ece["sampled_on"] if ece else None,
        "soil_ec_other_extract": _other_extract_label(other_extract),
        # The surface's newest ECe when it is not the current one (behind a newer non-ECe
        # extract, or too old): the salinity class is unknown.
        "soil_ec_prior_ece": _prior_ece_label(prior_ece),
        # The critical ECe of any depth that no later one answers; it escalates
        # (_critical_ece_not_in_class).
        "soil_ec_critical": ece_label(ece_evidence["critical_ece"]),
        "soil_ec_surface_status": ece_evidence["surface_status"],
        "soil_ec_layers": [ece_label(r) for r in ece_evidence["layers"]],
        "soil_sampled_on_source": soil.get("sampled_on_source") if soil else None,
    }


def _other_extract_label(reading) -> dict | None:
    if not reading:
        return None
    return {
        "value_dsm": reading["value"],
        "extraction_method": reading["extraction_method"],
        "result_id": reading["result_id"],
        "sampled_on": reading["sampled_on"].isoformat() if reading.get("sampled_on") else None,
        "ece": False,
    }


def _prior_ece_label(reading) -> dict | None:
    if not reading:
        return None
    from core.thresholds import SALINITY_CRITICAL_ECE

    return {
        "value_dsm": reading["value"],
        "source": reading["source"],
        "evidence_ref": reading["evidence_ref"],
        "sampled_on": reading["sampled_on"].isoformat() if reading.get("sampled_on") else None,
        "critical": float(reading["value"]) >= SALINITY_CRITICAL_ECE,
    }


def _escalate_critical_ece_not_in_class(state: dict, fresh: dict) -> None:
    """Escalate auto -> human_review when ``_critical_ece_not_in_class`` (in place)."""
    if _critical_ece_not_in_class(fresh) and state.get("execution_mode") == "auto":
        state["execution_mode"] = "human_review"
        if state.get("validity") == "valid":
            state["validity"] = "degraded"
        state.setdefault("reasons_ar", []).append(critical_ece_ar(fresh["soil_ec_critical"]))


#: Weather quality declarations that withhold automatic execution (the owner's
#: ``current`` product: ``validated`` | ``degraded`` | ``insufficient``).
_WEATHER_QUALITY_NOT_VALIDATED = frozenset({"degraded", "insufficient", "invalid"})


def _escalate_weather_quality_not_validated(state: dict, fresh: dict) -> None:
    """Escalate auto -> human_review when the cached weather is declared not validated.

    R-DX02: the automation cache dropped the owner's ``quality_status``, so a ``degraded``
    reading fed the field state as if validated. Escalation only, never a downgrade.
    """
    quality = fresh.get("weather_quality_status")
    if quality not in _WEATHER_QUALITY_NOT_VALIDATED or state.get("execution_mode") != "auto":
        return
    state["execution_mode"] = "human_review"
    if state.get("validity") == "valid":
        state["validity"] = "degraded"
    state.setdefault("reasons_ar", []).append(
        f"جودة الطقس المُعلَنة من مالكه «{quality}» لا «validated» — تتطلّب مراجعة بشريّة."
    )


def _critical_ece_not_in_class(fresh: dict) -> dict | None:
    """The critical ECe the surface's own class does not show: below it, elsewhere in the field,
    past its age or behind another extract. Salinity>Vigor must not fail open."""
    return critical_beside(fresh.get("soil_ec"), fresh.get("soil_ec_critical"))


async def _et0_from_weather_payload(
    data_json, lat, elevation_m, doy: int, *, tenant_id=None
) -> float | None:
    """يجلب ET0 (مم/يوم) لليوم من **منتج محرّك الطقس** (WS-C.1b Zero-Legacy).

    يستخرج temp_min/max لليوم من ``data_json["daily"]`` ثمّ يستدعي ``get_et0_product``
    (النواة تُنفَّذ في المحرّك: Penman-Monteith إن توفّر إشعاع/رطوبة/رياح، وإلّا Hargreaves).
    **لا نواة ET0 محلّيّة** — لم يعد هذا مُنتِجاً محلّيّاً، بل مستهلِكاً للمنتج المرجعيّ.
    **صدق + fail-safe صارم:** أيّ نقص/شكل غير متوقَّع/تعذّر المحرّك (HTTPException 502) ⇒
    ``None`` (لا اختلاق، لا حساب محلّيّ بديل) — فالحقل ``etc_mm`` ببساطة يغيب. الحالة
    القانونيّة إسقاط best-effort: غياب المحرّك لا يكسر التحكيم القائم.
    """
    try:
        from api.weather_service_client import get_et0_product

        if isinstance(data_json, str):
            data_json = json.loads(data_json)
        daily = (data_json or {}).get("daily") or {}

        def _first(seq):
            return seq[0] if isinstance(seq, list) and seq else None

        tmax = _first(daily.get("temperature_2m_max"))
        tmin = _first(daily.get("temperature_2m_min"))
        if tmax is None or tmin is None:
            return None
        # اختياريّ لـPenman-Monteith (وإلّا يتدرّج المحرّك إلى Hargreaves — حرارة فقط):
        rh = _first(daily.get("relative_humidity_2m_mean"))
        # The cached daily contract exposes a maximum at 10 m, not a mean at
        # 2 m. No canonical mean/height conversion is available on this raw
        # payload path. Keep the PM input missing so the weather engine can
        # declare its thermal fallback; never rename a gust/maximum as a mean.
        wind = None
        srad = _first(daily.get("shortwave_radiation_sum"))
        product = await get_et0_product(
            t_max_c=float(tmax),
            t_min_c=float(tmin),
            solar_rad_mj_m2=float(srad) if srad is not None else None,
            rh_mean_pct=float(rh) if rh is not None else None,
            wind_2m_ms=float(wind) if wind is not None else None,
            lat_deg=float(lat) if lat is not None else 15.5,
            elevation_m=float(elevation_m) if elevation_m is not None else 2000.0,
            day_of_year=doy,
            tenant_id=tenant_id,
        )
        et0 = (product or {}).get("et0_mm")
        if et0 is None:
            return None
        return round(float(et0), 2)
    except Exception:  # noqa: BLE001 — صدق/fail-safe: تعذّر المحرّك/نقص ⇒ None (لا ET0 مُلفَّق)
        return None


def _demand_class(etc_mm: float) -> str:
    """تصنيف طلب ETc — يطابق عتبات النواة (agronomic_state_engine: >8 high / >4 medium)."""
    return "high" if etc_mm > 8.0 else "medium" if etc_mm > 4.0 else "low"


def _weatherday_from_payload(data_json, lat, doy: int):
    """Build the dual-Kc weather day from a normalized weather-service forecast day."""
    from math import isfinite

    from core.engines.fao56 import WeatherDay

    from api.water_ledger_inputs import et0_weather_inputs

    if not isinstance(data_json, dict):
        return None
    pm = et0_weather_inputs(data_json)
    tmax = data_json.get("temp_max_c")
    tmin = data_json.get("temp_min_c")
    humidity = pm["rh_mean_pct"]
    wind = pm["wind_2m_ms"]
    radiation = pm["solar_rad_mj_m2"]
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
        for value in (tmax, tmin, humidity, wind, radiation)
    ):
        return None
    if tmin > tmax or radiation < 0:
        return None
    return WeatherDay(
        temp_max_c=tmax,
        temp_min_c=tmin,
        humidity_pct=humidity,
        wind_speed_m_s=wind,
        solar_radiation_mj_m2=radiation,
        latitude_deg=float(lat),
        elevation_m=0.0,  # Unused by dual Kc when ET0 is supplied by weather-service.
        day_of_year=doy,
    )


async def _dual_weather_inputs(lat, lon, elevation_m, *, as_of: date, tenant_id):
    """Fetch a single dated forecast and use it for both reference ET0 and dual Kc."""
    from api.weather_service_client import get_et0_product, get_weather_forecast

    forecast = await get_weather_forecast(float(lat), float(lon), days=1)
    day = next(
        (d for d in (forecast.get("days") or []) if d.get("date") == as_of.isoformat()), None
    )
    if day is None:
        return None, None
    weather = _weatherday_from_payload(day, lat, as_of.timetuple().tm_yday)
    if weather is None:
        return None, None
    product = await get_et0_product(
        t_max_c=weather.temp_max_c,
        t_min_c=weather.temp_min_c,
        solar_rad_mj_m2=weather.solar_radiation_mj_m2,
        rh_mean_pct=weather.humidity_pct,
        wind_2m_ms=weather.wind_speed_m_s,
        lat_deg=weather.latitude_deg,
        elevation_m=float(elevation_m) if elevation_m is not None else None,
        day_of_year=weather.day_of_year,
        tenant_id=tenant_id,
    )
    # A numeric ET0 marked degraded (e.g. sea-level pressure when the field has no
    # elevation) is not a reference value; the caller then keeps the single-Kc path.
    from math import isfinite

    from api.water_ledger_inputs import et0_product_is_reference

    et0 = (product or {}).get("et0_mm")
    if not et0_product_is_reference(product) or not isinstance(et0, (int, float)):
        return None, None
    if isinstance(et0, bool) or not isfinite(et0):
        return None, None
    return day, round(float(et0), 2)


def _apply_canonical_etc_dual(
    water: dict,
    crop_id,
    days_after_planting,
    et0_mm,
    weather_payload,
    lat,
    ndvi_mean,
    day_of_year: int | None = None,
) -> None:
    """إغلاق ETc-dual في كتلة `water` خلف feature flag (default off) — يُعدّل `water` مكانيّاً.

    العلم OFF (افتراضيّ) ⇒ `etc_source="single_kc"` بلا تغيير (سلوك محفوظ). العلم ON +
    مدخلات كافية ⇒ ETc بالنهج المزدوج `(Kcb·Ks+Ke)·ET0` بنفس ET0 الكنسيّ (et0_override)،
    والملوحة **غير مطبّقة** (soil_ece=None، قرار H5)، وde_mm=0 معلَن كافتراض. مدخلات ناقصة
    ⇒ تراجع إلى single + `etc_disabled_reason="dual_inputs_unavailable"` (declare reason).
    best-effort: أيّ تعذّر ⇒ يبقى single (لا يكسر الحالة).
    """
    if not is_enabled(_CANONICAL_ETC_DUAL_FLAG, os.getenv(_CANONICAL_ETC_DUAL_FLAG)):
        water["etc_source"] = "single_kc"
        return
    # العلم ON: حاول النهج المزدوج إن توفّر الأساس (محصول/عمر/ET0/طقس).
    if crop_id is None or days_after_planting is None or et0_mm is None:
        water.update(etc_source="single_kc", etc_disabled_reason="dual_inputs_unavailable")
        return
    try:
        from core.engines.fao56 import compute_etc_dual
        from core.season_phenology import crop_kc_profile

        # The forecast day and ET0 are for the projection's as_of; date.today() can differ
        # across midnight.
        doy = day_of_year if day_of_year is not None else date.today().timetuple().tm_yday
        wd = _weatherday_from_payload(weather_payload, lat, doy)
        profile = crop_kc_profile(crop_id)
        if wd is None or profile is None:
            water.update(etc_source="single_kc", etc_disabled_reason="dual_inputs_unavailable")
            return
        r = compute_etc_dual(
            wd,
            profile,
            days_after_planting,
            soil_ece=None,  # الملوحة غير مطبّقة افتراضيّاً (قرار H5) — لا تُدخَل ضمنيّاً
            ndvi=ndvi_mean,
            de_mm=0.0,
            et0_override=et0_mm,
        )
        dual_assumptions = [
            *r.assumptions,
            "salinity_disabled_by_default",
            "surface_depletion_untracked_assumed_zero",
        ]
        water["etc_mm"] = r.etc_dual_mm
        water["etc_demand_class"] = _demand_class(r.etc_dual_mm)
        water.update(
            etc_source="dual_kc",
            etc_single_mm=r.etc_single_mm,
            etc_dual_mm=r.etc_dual_mm,
            kcb=r.kcb,
            ke=r.ke,
            dual_assumptions=dual_assumptions,
        )
    except Exception:  # noqa: BLE001 — best-effort: يبقى single عند أيّ تعذّر
        water.setdefault("etc_source", "single_kc")
        water.setdefault("etc_disabled_reason", "dual_inputs_unavailable")


def _apply_canonical_salinity(
    water: dict,
    soil_ec,
    salinity_class,
    crop_id,
    analysis_age_days,
    confidence=None,
) -> None:
    """إغلاق الملوحة الكنسيّة في كتلة `water` خلف feature flag (default off) — يُعدّل `water` مكانيّاً.

    الملوحة **قرار إدخال** لا تُفعَّل ضمنيّاً (فجوة H5). العلم OFF (افتراضيّ) ⇒ كتلة salinity
    تُعلن التعطيل صراحةً (لا حساب Ks، لا غسيل). العلم ON + تحليل EC موثوق ⇒ القرار يُشتقّ من
    **جودة البيانات** عبر :func:`salinity_decision` (core/salinity_policy): موثوق ⇒ applied
    مع Ks فعليّة (إن أمكن حلّ ملفّ المحصول، وإلّا None معلَناً)؛ غير موثوق ⇒ غير applied + سبب.
    fail-safe: غياب EC أو أيّ نقص ⇒ غير applied + سبب «لا تحليل موثوق» (لا رمي استثناء).
    ماء الريّ (ECw) غير مُدخَل هنا ⇒ متطلّب الغسيل غير محسوب (مُعلَن صراحةً، لا اختلاق).
    """
    src = "field_state.canonical"
    # العلم OFF (افتراضيّ): نُعلن التعطيل صراحةً — الملوحة قرار إدخال (H5).
    if not is_enabled(_CANONICAL_SALINITY_FLAG, os.getenv(_CANONICAL_SALINITY_FLAG)):
        water["salinity"] = {
            "applied": False,
            "salinity_class": salinity_class,
            "reason_ar": "معطّل افتراضيّاً (H5): الملوحة قرار إدخال",
            "source": src,
        }
        return

    # fail-safe: لا قياس EC ⇒ لا تحليل موثوق (لا رمي، لا تفعيل).
    if soil_ec is None:
        water["salinity"] = {
            "applied": False,
            "salinity_class": salinity_class,
            "reason_ar": "لا تحليل ملوحة موثوق (لا EC)",
            "source": src,
        }
        return

    try:
        from core.salinity_policy import salinity_decision

        decision = salinity_decision(
            soil_ece=soil_ec,
            water_ecw=None,  # ماء الريّ (ECw) غير مُدخَل ⇒ الغسيل غير محسوب (مُعلَن)
            analysis_age_days=analysis_age_days,
            confidence=confidence,
        )
        if not decision.enabled:
            water["salinity"] = {
                "applied": False,
                "salinity_class": salinity_class,
                "reason_ar": decision.reason_ar,
                "signals": decision.signals,
                "source": src,
            }
            return

        # تحليل موثوق + تفعيل ⇒ Ks فعليّة من نفس آليّة حلّ ملفّ المحصول (ETc-dual):
        # crop_kc_profile(crop_id) — إن تعذّر حلّ الملفّ ⇒ ks=None معلَناً (لا اختلاق).
        ks = None
        try:
            from core.engines.fao56 import salinity_stress_ks
            from core.season_phenology import crop_kc_profile

            profile = crop_kc_profile(crop_id)
            if profile is not None:
                ks = salinity_stress_ks(profile, float(soil_ec))
        except Exception:  # noqa: BLE001 — تعذّر حلّ الملفّ/Ks ⇒ ks=None (معلَن، لا اختلاق)
            ks = None

        water["salinity"] = {
            "applied": True,
            "salinity_class": salinity_class,
            "ks": ks,
            "reason_ar": decision.reason_ar,
            "signals": decision.signals,
            "leaching_requirement": None,
            "leaching_note_ar": "ماء الريّ (ECw) غير مُدخَل — الغسيل غير محسوب",
            "source": src,
        }
    except Exception:  # noqa: BLE001 — best-effort: أيّ تعذّر ⇒ غير applied (لا يكسر الحالة)
        water.setdefault(
            "salinity",
            {
                "applied": False,
                "salinity_class": salinity_class,
                "reason_ar": "لا تحليل ملوحة موثوق (لا EC)",
                "source": src,
            },
        )


def _ndvi_thresholds_for(crop_id, days_after_planting):
    """عتبات NDVI لمرحلة المحصول من **مظروف بطاقة المحصول** (إن وُجد) — ``None`` إن غير معايَر.

    صدق صريح: **لا عتبات NDVI معايَرة ميدانيّاً في النظام بعد** (لا بطاقة محصول تحمل قسم
    ``ndvi_thresholds``)، فهذا يُرجِع ``None`` دائماً حاليّاً — لا نختلق عتبات. مهيّأ للمستقبل:
    حين تُضاف عتبات معايَرة إلى البطاقة تُقرأ من هنا (threshold_source="crop_card").
    """
    if not crop_id:
        return None
    try:
        from core.crop_cards.loader import load_crop_card

        card = load_crop_card(crop_id)
        env = card.get("ndvi_thresholds") if isinstance(card, dict) else None
        return env or None
    except Exception:  # noqa: BLE001 — fail-safe: تعذّر تحميل البطاقة ⇒ None (لا اختلاق)
        return None


def _apply_ndvi_threshold_gating(state: dict, crop_id, days_after_planting) -> None:
    """C5: بوّابة عتبات NDVI خلف feature flag (default off) — يُعدّل ``remote_sensing`` مكانيّاً.

    يُعلن **صراحةً** سياسة عتبات NDVI بدل الإبهام (الفجوة C5: «NDVI معلوماتيّ لا يحكم
    الصلاحيّة»). OFF (افتراضيّ) أو غياب معايرة ⇒ ``calibration_status="insufficient_field_
    calibration"`` و``thresholds_applied=False`` (NDVI يبقى معلوماتيّاً). ON + بطاقة تحمل عتبات
    معايَرة ⇒ ``threshold_source="crop_card"`` و``thresholds_applied=True``. **لا يغيّر
    validity/execution_mode** ولا يختلق عتبات (صدق).
    """
    rs = state.get("remote_sensing")
    if not isinstance(rs, dict) or not rs.get("available"):
        return  # لا NDVI متاح ⇒ العتبات بلا معنى (نُبقي كتلة «غير متاح» الصادقة كما هي)
    enabled = is_enabled(_APPLY_NDVI_THRESHOLDS_FLAG, os.getenv(_APPLY_NDVI_THRESHOLDS_FLAG))
    thresholds = _ndvi_thresholds_for(crop_id, days_after_planting) if enabled else None
    applied = thresholds is not None
    rs["ndvi_thresholds_enabled"] = enabled
    rs["threshold_source"] = "crop_card" if applied else None
    rs["thresholds_applied"] = applied
    # صدق: العتبات غير المعايَرة (off أو لا بطاقة) ⇒ إعلان السبب صراحةً.
    rs["calibration_status"] = "calibrated" if applied else "insufficient_field_calibration"


def season_crop_context(field_crop_id, active, resolve):
    """(crop_id, variety_id, sowing_date, conflicts) من الموسم النشط فوق محصول بطاقة الحقل.

    محصول الموسم النشط الواحد يحكم؛ مخالفته لمحصول الحقل تُعلَن تعارضاً لا تُبتلَع، وموسمٌ
    مختلط المحاصيل لا يُنمذَج (crop_id=None). دالّة نقيّة: ``active`` صفّ seasons أو None.
    """
    if active is None:
        return field_crop_id, None, None, []
    crop_id, conflicts = field_crop_id, []
    raw = active.get("crops")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = []
    if isinstance(raw, list) and len(raw) == 1 and (season_crop := resolve(raw[0])):
        if field_crop_id and season_crop != field_crop_id:
            conflicts.append(
                {
                    "type": "field_season_crop_mismatch",
                    "field_crop": field_crop_id,
                    "season_crop": season_crop,
                    "requires_review": True,
                }
            )
        crop_id = season_crop
    elif isinstance(raw, list) and len(raw) > 1:
        conflicts.append({"type": "mixed_crop_not_modeled", "requires_review": True})
        crop_id = None
    variety_id = str(active.get("cultivar") or "").strip() or None
    return crop_id, variety_id, active.get("sowing_date"), conflicts


def escalate_context_conflicts(state: dict) -> None:
    """تعارض محصول/صنف (من الإسقاط أو النواة) يُصعّد نمط auto إلى مراجعة بشريّة.

    تصعيد سلامة لا تخفيض (نظير الملوحة الحرجة وثقة الحدّ): لا يلمس إلّا auto/valid، فيصل
    إلى كلّ مستهلك يقرأ ``execution_mode`` (requires_review في التوصيات وتقدير الغلّة).
    """
    contradictions = (state.get("agronomic") or {}).get("contradictions") or []
    conflicts = list(state.get("context_conflicts") or []) + [
        c
        for c in contradictions
        if isinstance(c, dict) and c.get("type") == "variety_crop_mismatch"
    ]
    if not conflicts or state.get("execution_mode") != "auto":
        return
    state["execution_mode"] = "human_review"
    if state.get("validity") == "valid":
        state["validity"] = "degraded"
    kinds = "، ".join(sorted({str(c.get("type")) for c in conflicts}))
    state.setdefault("reasons_ar", []).append(
        f"تعارض في سياق المحصول/الصنف ({kinds}) — استُبعِدت الخصائص المتعارضة وتلزم مراجعة بشريّة."
    )


def _to_observed_at_iso(val: object) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=UTC).isoformat()
    s = str(val).strip()
    return s or None


def _compose_agronomic(
    field_id: str,
    tenant_id,
    ndvi_mean,
    soil_ec,
    crop_id: str | None = None,
    days_after_planting: int | None = None,
    et0_mm: float | None = None,
    variety_id: str | None = None,
    ndvi_observed_at=None,
    soil_ec_observed_at=None,
    today=None,
) -> dict | None:
    """يستدعي النواة الزراعيّة الغنيّة compose_field_state (دالّة نقيّة بلا شبكة)
    لدمج الحقائق الزراعيّة + التحكيم (Salinity>Vigor) في الحالة القانونيّة.

    Bundle D (D1): يمرّر سياق المحصول (``crop_id``/``days_after_planting``) فتُحسَب Kc،
    وإشارة ``et0`` فيُحقَن ETc الكنسيّ (Kc·ET0) في operational_truths — إضافة صرفة لا تمسّ
    التحكيم. صدق + fail-safe: لا إشارات ⇒ None؛ وأيّ تعذّر استيراد/حساب ⇒ None دون كسر
    recompute (الحالة التشغيليّة تبقى من resolve_field_state).
    """
    try:
        from core.agronomic_state_engine import (
            CropContext,
            SignalInput,
            compose_field_state,
        )

        signals = []
        if ndvi_mean is not None:
            signals.append(
                SignalInput(
                    source="ndvi",
                    value=float(ndvi_mean),
                    observed_at=_to_observed_at_iso(ndvi_observed_at),
                    current=current_ndvi(ndvi_mean, ndvi_observed_at, today) is not None,
                )
            )
        if soil_ec is not None:
            signals.append(
                SignalInput(
                    source="soil_ec",
                    value=float(soil_ec),
                    observed_at=_to_observed_at_iso(soil_ec_observed_at),
                )
            )
        if not signals:
            return None
        # ET0 يُمرَّر عبر CropContext (مع المحصول/العمر) فتُحسَب Kc ويُحقَن ETc = Kc·ET0.
        crop_context = None
        if crop_id is not None and days_after_planting is not None:
            # accumulated_gdd is not passed (declared, W1-10 review): recompute runs inside the
            # tenant connection and makes no weather-service read, so the engine's
            # phenology_stage is the resolver's calendar fallback and says so in
            # phenology_stage_source / phenology_stage_fallback_reason.
            crop_context = CropContext(
                crop_id=crop_id,
                days_after_planting=days_after_planting,
                et0_mm=float(et0_mm) if et0_mm is not None else None,
                variety_id=variety_id,
            )
        cs = compose_field_state(
            field_id,
            signals,
            crop_context=crop_context,
            tenant_id=str(tenant_id) if tenant_id else None,
        )
        return {
            "operational_truths": dict(cs.operational_truths),
            "confidence": cs.confidence,
            "confidence_reason": cs.confidence_reason,
            "contradictions": list(cs.contradictions),
            "provenance": list(cs.provenance),
            "signal_observations": [
                {"source": source, "observed_at": observed}
                for source, observed in cs.signal_observations
            ],
        }
    except Exception:  # noqa: BLE001 — توحيد best-effort، لا يكسر الحالة التشغيليّة
        # هذا المسار يُفعّل تصعيد السلامة (Salinity>Vigor) — الفشل الصامت يعطّل
        # التحكيم. نُسجّل الأثر (مع إبقاء fail-safe) ليُكشَف تشخيصيّاً (مراجعة Copilot).
        logger.warning("compose_field_state تعذّر للحقل %s — تخطّي التحكيم", field_id, exc_info=True)
        return None


class FieldStateVersionConflict(Exception):
    """An ``expected_version`` write found another version stored (optimistic concurrency)."""

    def __init__(self, field_id: str, expected_version: int):
        super().__init__(
            f"field_state_version_conflict: field {field_id!r} is not at version {expected_version}"
        )
        self.field_id = field_id
        self.expected_version = expected_version


async def recompute_field_state(
    conn, field_id: str, *, expected_version: int | None = None, persist: bool = True
) -> dict:
    """يعيد حساب الحالة القانونيّة للحقل ويحفظها في إسقاط field_state (UPSERT).

    يُرجِع {"state": <dict>, "changed": <bool>} حيث changed = تبدّلت الصلاحيّة أو
    نمط التنفيذ عن المحفوظ سابقاً (أو لا صفّ سابق). يُستدعى ضمن tenant_connection.
    صدق: غياب tenant_id للحقل (غير موجود) ⇒ لا حفظ، تُعاد الحالة المحسوبة فقط.

    With ``persist=False``, return the computed projection without changing the owner row.
    Versioning (v132 ``field_state.version``): every write that changes the row bumps
    ``version`` by one inside the same UPSERT statement (``version = field_state.version + 1``),
    so two recomputes always leave version+2, whatever their interleaving. A new row starts at 1.
    ``expected_version`` makes the write conditional: the UPDATE applies only while the stored
    version still equals it, and a stale writer gets ``FieldStateVersionConflict`` with nothing
    written. ``expected_version=0`` means "create only": it refuses when a row already exists.
    """
    if expected_version is not None and (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 0
    ):
        raise ValueError("expected_version must be a non-negative integer")
    evaluation_date = date.today()
    fresh = await gather_field_freshness(conn, field_id)
    # The age of an NDVI value is that of its own image: a newer one may have been refused. Without a
    # value there is no NDVI evidence, however fresh the last scene of the catalogue is.
    ndvi_dated = fresh.get("ndvi_mean") is not None
    inputs = build_state_inputs(
        last_image_date=fresh.get("ndvi_date") if ndvi_dated else None,
        latest_soil_sampled_on=fresh["latest_soil_sampled_on"],
        weather_age_hours=fresh["weather_age_hours"],
        today=evaluation_date,
    )
    state = resolve_field_state(field_id, **inputs).to_dict()
    state["inputs"] = inputs  # شفافيّة التدقيق: المصادر التي دخلت القرار
    # Stage D: قيمة NDVI الحقيقيّة (صورة معتمَدة عبر raster: قمر أو درون) —
    # معلوماتيّة لا تُغيّر صلاحيّة القرار (تغيير عتبات أغرونوميّة يحتاج تحقّقاً
    # ميدانيّاً). صدق: لا قيمة محسوبة ⇒ available=false لا رقم مُلفَّق.
    _ndvi = fresh.get("ndvi_mean")
    state["remote_sensing"] = {
        "available": _ndvi is not None,
        "ndvi_mean": _ndvi,
        "ndvi_date": fresh["ndvi_date"].isoformat() if fresh.get("ndvi_date") else None,
        "source": "raster-service (satellite or drone)" if _ndvi is not None else None,
    }
    # W1-03: أيّ مخزن مختبريّ غذّى نضارة التربة وEC (soil_lab_results أو القديم الموسوم).
    state["soil_lab"] = {
        "available": fresh.get("soil_lab_source") is not None,
        "source": fresh.get("soil_lab_source"),
        "ec_dsm": fresh.get("soil_ec"),
        "ec_source": fresh.get("soil_ec_source"),
        "ec_result_id": fresh.get("soil_ec_result_id"),
        "ec_evidence_ref": fresh.get("soil_ec_evidence_ref"),
        "ec_sampled_on": (
            fresh["soil_ec_sampled_on"].isoformat() if fresh.get("soil_ec_sampled_on") else None
        ),
        # EC not measured on a saturated paste: shown labelled, never used as ECe.
        "ec_other_extract": fresh.get("soil_ec_other_extract"),
        # The ECe behind that extract (not current; a critical one still escalates).
        "ec_prior_ece": fresh.get("soil_ec_prior_ece"),
        "ece_unknown_prior_critical": fresh.get("soil_ec") is None
        and _critical_ece_not_in_class(fresh) is not None,
        # The four answers are kept apart: the surface above (``ec_dsm``), why it is missing, the
        # critical one of any depth, and what each depth was measured at. The root zone needs the
        # crop's rooting depth: ``canonical_root_zone_profile``.
        "surface_status": fresh.get("soil_ec_surface_status", "missing"),
        "critical_ece": _critical_ece_not_in_class(fresh),
        "ece_layers": fresh.get("soil_ec_layers") or [],
        "sampled_on_source": fresh.get("soil_sampled_on_source"),
    }

    tenant_id = await conn.fetchval("SELECT tenant_id FROM fields WHERE field_id = $1", field_id)
    if tenant_id is None:
        # الحقل غير موجود ضمن المستأجِر — لا نحفظ إسقاطاً يتيماً (الحالة تُعاد فقط).
        return {"state": state, "changed": False}

    # Bundle D (D1): مصدر ET0 الكنسيّ + سياق المحصول (Kc/العمر) لحقن ETc في الحالة القانونيّة.
    # **إضافيّ best-effort:** أيّ نقص (محصول/تاريخ زراعة/طقس) ⇒ القيمة None (الحقل يغيب، لا اختلاق)
    # ولا يكسر التحكيم القائم (الملوحة/الصلاحيّة تبقى تُحسَب كما كانت).
    crop_id = None
    variety_id = None
    days_after_planting = None
    et0_mm = None
    dual_weather_payload = None
    field_lat = None
    as_of = date.today()
    try:
        from core.season_phenology import resolve_crop_id

        fmeta = await conn.fetchrow(
            "SELECT crop, planting_date, lat, lon, elevation_m FROM fields WHERE field_id = $1",
            field_id,
        )
        if fmeta is not None:
            crop_id = resolve_crop_id(fmeta["crop"])
            field_lat = fmeta["lat"]
            planting = fmeta["planting_date"]
            # The active season overrides the field display crop, but a disagreement is
            # visible in the projection. Never combine two crop cards silently.
            active = await conn.fetchrow(
                "SELECT crops, cultivar, sowing_date FROM seasons "
                "WHERE field_id = $1 AND status = 'active' "
                "ORDER BY created_at DESC LIMIT 1",
                field_id,
            )
            crop_id, variety_id, season_sowing, conflicts = season_crop_context(
                crop_id, dict(active) if active is not None else None, resolve_crop_id
            )
            if conflicts:
                state.setdefault("context_conflicts", []).extend(conflicts)
            planting = season_sowing or planting
            if planting is not None:
                dap = (as_of - planting).days
                days_after_planting = dap if dap >= 0 else None
            if (
                crop_id is not None
                and days_after_planting is not None
                and field_lat is not None
                and fmeta["lon"] is not None
                and is_enabled(_CANONICAL_ETC_DUAL_FLAG, os.getenv(_CANONICAL_ETC_DUAL_FLAG))
            ):
                try:
                    dual_weather_payload, et0_mm = await _dual_weather_inputs(
                        field_lat,
                        fmeta["lon"],
                        fmeta["elevation_m"],
                        as_of=as_of,
                        tenant_id=tenant_id,
                    )
                except Exception:  # noqa: BLE001 — allow the cached single-Kc path
                    logger.warning(
                        "Dual-Kc forecast unavailable for field %s", field_id, exc_info=True
                    )
            if et0_mm is None:
                wrow = await conn.fetchrow(
                    "SELECT c.data_json FROM weather_automation_cache c "
                    "JOIN weather_automation_locations l ON l.location_key = c.location_key "
                    "WHERE l.field_id = $1 AND c.fetched_at IS NOT NULL "
                    "AND (l.registered_at IS NULL OR c.fetched_at >= l.registered_at) "
                    "ORDER BY c.fetched_at DESC LIMIT 1",
                    field_id,
                )
                if wrow is not None:
                    et0_mm = await _et0_from_weather_payload(
                        wrow["data_json"],
                        field_lat,
                        None,
                        as_of.timetuple().tm_yday,
                        tenant_id=tenant_id,
                    )
    except Exception:  # noqa: BLE001 — توحيد المياه best-effort، لا يكسر الحالة التشغيليّة
        logger.warning("تعذّر اشتقاق ET0/سياق المحصول للحقل %s — يُتخطّى ETc", field_id, exc_info=True)

    # C5: بوّابة عتبات NDVI (إغلاق خلف feature flag، default off): NDVI يبقى **معلوماتيّاً
    # لا يحكم الصلاحيّة** ما لم تُفعَّل العتبات، والكتلة تُعلن **صراحةً** سبب التعطيل
    # (insufficient_field_calibration) بدل الإبهام — لا عتبات مُلفَّقة (صدق).
    _apply_ndvi_threshold_gating(state, crop_id, days_after_planting)

    # Stage E (توحيد النواة): ادمج الحقائق الزراعيّة الغنيّة (compose_field_state)
    # في الحالة القانونيّة — فيصبح الإسقاط مصدر الحقيقة الموحّد (حقائق + جاهزيّة).
    # التحكيم يَحكُم فعليّاً: ملوحة تربة حرجة تُصعّد نمط التنفيذ للمراجعة البشريّة
    # رغم خُضرة NDVI (Salinity>Vigor) — تصعيد سلامة لا تخفيض، ولا يغيّر أرقاماً
    # زراعيّة (يطبّق منطق النواة الموجود فقط).
    agronomic = _compose_agronomic(
        field_id,
        tenant_id,
        fresh.get("ndvi_mean"),
        fresh.get("soil_ec"),
        crop_id=crop_id,
        days_after_planting=days_after_planting,
        et0_mm=et0_mm,
        variety_id=variety_id,
        ndvi_observed_at=fresh.get("ndvi_date"),
        soil_ec_observed_at=fresh.get("soil_ec_sampled_on") or fresh.get("latest_soil_sampled_on"),
        today=evaluation_date,
    )
    if agronomic is not None:
        state["agronomic"] = agronomic
        # Bundle D (D3): كتلة المياه الكنسيّة المقروءة من مكان واحد (لا حساب، لا تغيير قرار) —
        # يقرؤها المستهلكون بدل تعدّد مصادر ET0/ETc. غياب القيم ⇒ None (لا تُسقَط، لا اختلاق).
        water = canonical_water(agronomic["operational_truths"])
        if water is not None:
            state["water"] = water
            # ETc-dual canonical (إغلاق خلف feature flag، default off): العلم off ⇒ single كما
            # هو؛ on + مدخلات ⇒ etc من النهج المزدوج بنفس ET0 الكنسيّ؛ on + نقص ⇒ single + سبب.
            _apply_canonical_etc_dual(
                water,
                crop_id,
                days_after_planting,
                et0_mm,
                dual_weather_payload,
                field_lat,
                current_ndvi(fresh.get("ndvi_mean"), fresh.get("ndvi_date"), evaluation_date),
                day_of_year=as_of.timetuple().tm_yday,
            )
            # الملوحة الكنسيّة (H5-residual، خلف feature flag، default off): الملوحة قرار
            # إدخال لا تُفعَّل ضمنيّاً. off ⇒ كتلة تُعلن التعطيل؛ on + تحليل موثوق ⇒ قرار من
            # جودة البيانات + Ks فعليّة. best-effort: أيّ تعذّر ⇒ لا تكسر الحالة التشغيليّة.
            try:
                _apply_canonical_salinity(
                    water,
                    fresh.get("soil_ec"),
                    agronomic["operational_truths"].get("salinity_class"),
                    crop_id,
                    # The ECe's own sample age: a newer sample without EC is not fresh salinity.
                    _days_since(fresh.get("soil_ec_sampled_on"), evaluation_date),
                    confidence=agronomic.get("confidence"),
                )
            except Exception:  # noqa: BLE001 — ملوحة best-effort، لا تكسر الحالة التشغيليّة
                logger.warning(
                    "تعذّر تطبيق الملوحة الكنسيّة للحقل %s — تُتخطّى كتلة salinity",
                    field_id,
                    exc_info=True,
                )
        if (
            agronomic["operational_truths"].get("salinity_class") == "critical"
            and state["execution_mode"] == "auto"
        ):
            state["execution_mode"] = "human_review"
            if state["validity"] == "valid":
                state["validity"] = "degraded"
            state.setdefault("reasons_ar", []).append(
                "ملوحة تربة حرجة (تحكيم النواة الزراعيّة: الملوحة تَحكُم رغم خُضرة "
                "NDVI) — تتطلّب مراجعة بشريّة."
            )

    # W1-03: a critical ECe the surface's class does not show (below it, too old, or behind
    # another extract). Not fed to the engine as the surface's, but Salinity>Vigor must not fail
    # open: the same escalation as a critical class, whether or not the agronomic core ran.
    _escalate_critical_ece_not_in_class(state, fresh)

    # R-DX02: a weather reading its owner declared degraded/insufficient is not auto-grade.
    _escalate_weather_quality_not_validated(state, fresh)

    # تعارض محصول الحقل/الموسم أو صنفٌ من محصولٍ آخر ⇒ مراجعة بشريّة (تصعيد لا تخفيض).
    escalate_context_conflicts(state)

    # Bundle B: ثقة الحدود الكنسيّة — اقرأ جودة الحدّ المخزَّنة (يهدّفها مسار
    # boundaries عبر score_boundary) من **مصدر واحد** وأسقِطها ككتلة boundary.
    # best-effort: غياب صفّ/ثقة ⇒ لا كتلة (صدق، لا اختلاق) ولا تصعيد.
    try:
        brow = await conn.fetchrow(
            "SELECT confidence_score, source_type, model_version, review_status "
            "FROM field_boundaries WHERE field_id = $1",
            field_id,
        )
        boundary = canonical_boundary(dict(brow) if brow is not None else None)
        if boundary is not None:
            state["boundary"] = boundary
            # تصعيد ثقة الحدّ — حدّ منخفض الثقة (< العتبة) يُصعّد نمط التنفيذ
            # للمراجعة البشريّة (نظير تصعيد الملوحة الحرجة): تصعيد سلامة لا تخفيض —
            # لا يلمس إلّا حالة auto/valid ولا يغيّر أرقاماً. الدافع: خطأ الترسيم
            # يتسرّب بصمت إلى المساحة/الريّ/الإنتاجيّة ما لم يُكشَف للمراجعة.
            if boundary["review_recommended"] and state["execution_mode"] == "auto":
                state["execution_mode"] = "human_review"
                if state["validity"] == "valid":
                    state["validity"] = "degraded"
                state.setdefault("reasons_ar", []).append(
                    f"ثقة حدّ الحقل منخفضة ({boundary['boundary_confidence']:.2f} < "
                    f"{CONFIDENCE_REVIEW_THRESHOLD:.2f}) — قد تتسرّب أخطاء الترسيم إلى "
                    "المساحة/الريّ/الإنتاجيّة، تتطلّب مراجعة بشريّة."
                )
    except Exception:  # noqa: BLE001 — قراءة الحدّ best-effort، لا تكسر الحالة التشغيليّة
        logger.warning("تعذّر قراءة ثقة حدّ الحقل %s — تُتخطّى كتلة boundary", field_id, exc_info=True)

    # Bundle D (D2): الإجهاد المائيّ الكنسيّ. اقرأ أحدث استنزاف (Dr) + الثقة من دفتر
    # المياه (water_ledger) واشتقّ TAW، فأسقِط كتلة water_stress بمستويات
    # NORMAL/WATCH/CRITICAL + تأكيد طيفيّ (NDMI+MSI) + أهليّة التصعيد (D2b). التصعيد
    # ESCALATE→human_review خلف feature flag (default off، قرار المستخدم). best-effort:
    # غياب Dr موثوق ⇒ لا كتلة (صدق، لا قرار على غياب).
    try:
        lrow = await conn.fetchrow(
            "SELECT depletion_mm, soil_moisture_pct, confidence, ledger_date FROM water_ledger "
            "WHERE field_id = $1 AND ledger_date <= $2 "
            "AND (ledger_date < $2 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL) ORDER BY ledger_date DESC LIMIT 1",
            field_id,
            last_entry_day(),
        )
        # أحدث صفّ ليس بالضرورة حاضراً: أقدم من 72 س (irrigation_state_guard) ⇒ كتلة غير
        # متاحة بقيد مُعلَن، لا صنف إجهاد ولا تصعيد على استنزاف قديم.
        ledger_freshness = (
            water_ledger_row_freshness(dict(lrow).get("ledger_date"), datetime.now(UTC))
            if lrow is not None and lrow["depletion_mm"] is not None
            else None
        )
        if ledger_freshness is not None and not ledger_freshness["current"]:
            state["water_stress"] = stale_ledger_water_stress(ledger_freshness)
        elif ledger_freshness is not None:
            from .soil_water import soil_water_params

            # TAW من النسيج (افتراضيّ احتياطيّ) × عمق جذور افتراضيّ موسوم — موسومة
            # calibrated=False صدقاً (معايرة يمنيّة فجوة موثّقة، لا اختلاق دقّة).
            sw = soil_water_params(texture=None)
            spectral_product = None
            try:
                spectral_product = await resolve_canonical_spectral_state(
                    field_id=field_id, tenant_id=str(tenant_id)
                )
            except Exception:  # noqa: BLE001 -- missing QA never suppresses physical stress
                logger.warning("Spectral product unavailable for field %s", field_id)
            stress = canonical_water_stress(
                {
                    "depletion_mm": lrow["depletion_mm"],
                    "taw_mm": sw["taw_mm"],
                    "raw_fraction": sw["raw_fraction"],
                    "depletion_confidence": lrow["confidence"],
                    "soil_moisture_pct": lrow["soil_moisture_pct"],
                    **water_stress_spectral_inputs(spectral_product),
                },
                as_of=evaluation_date,
                max_spectral_age_days=SPECTRAL_MAX_AGE_DAYS,
            )
            if stress is not None:
                stress["ledger_age_hours"] = ledger_freshness["age_hours"]
                state["water_stress"] = stress
                # D2b: التصعيد خلف العلم (default off). المسند الكامل (الأهليّة) مُعلَن
                # دائماً؛ human_review لا يقع إلّا عند تفعيل العلم — صدق: نُعلن سبب
                # التعطيل. تصعيد سلامة لا تخفيض: لا يلمس إلّا auto/valid.
                flag_on = is_enabled(
                    _WATER_STRESS_ESCALATION_FLAG, os.getenv(_WATER_STRESS_ESCALATION_FLAG)
                )
                eligible = stress.get("escalation_eligible") is True
                stress["escalation_triggered"] = bool(eligible and flag_on)
                stress["disabled_reason"] = (
                    "feature_flag_off" if (eligible and not flag_on) else None
                )
                if stress["escalation_triggered"] and state["execution_mode"] == "auto":
                    state["execution_mode"] = "human_review"
                    if state["validity"] == "valid":
                        state["validity"] = "degraded"
                    state.setdefault("reasons_ar", []).append(
                        f"إجهاد مائيّ حرج مؤكَّد طيفيّاً (AWF={stress['water_stress_awf']:.2f}≤0.2، "
                        "NDMI+MSI) — يتطلّب مراجعة بشريّة."
                    )
    except Exception:  # noqa: BLE001 — قراءة الإجهاد best-effort، لا تكسر الحالة التشغيليّة
        logger.warning(
            "تعذّر قراءة الإجهاد المائيّ للحقل %s — تُتخطّى كتلة water_stress", field_id, exc_info=True
        )

    # مؤشّر جاهزيّة بيانات الحقل (Field Data Readiness) — تجميع معلوماتيّ صرف للإشارات
    # القائمة (نضارة/ثقة/معايرة/تغطية) في درجة واحدة مُفسَّرة + إرشاد عمليّ. لا حساب جديد،
    # لا تغيير قرار (validity/execution_mode). يُحسب أخيراً بعد اكتمال كلّ الكتل.
    try:
        readiness = compute_field_readiness(state)
        if readiness is not None:
            state["readiness"] = readiness
    except Exception:  # noqa: BLE001 — تجميع best-effort، لا يكسر الحالة التشغيليّة
        logger.warning(
            "تعذّر حساب جاهزيّة بيانات الحقل %s — تُتخطّى كتلة readiness", field_id, exc_info=True
        )

    if not persist:
        return {"state": state, "changed": False}

    prev = await conn.fetchrow(
        "SELECT validity, execution_mode FROM field_state WHERE field_id = $1",
        field_id,
    )
    changed = (
        prev is None
        or prev["validity"] != state["validity"]
        or prev["execution_mode"] != state["execution_mode"]
    )
    if expected_version is not None and prev is None and expected_version != 0:
        # The caller read a version that no longer exists (or never did): refuse the write.
        raise FieldStateVersionConflict(field_id, expected_version)

    # Optimistic concurrency: with an expected version the conflict branch updates only while
    # the stored version still matches; a stale writer then affects no row ("INSERT 0 0").
    version_guard = "" if expected_version is None else "\n        WHERE field_state.version = $14"
    version_args = () if expected_version is None else (expected_version,)
    status = await conn.execute(
        """
        INSERT INTO field_state
            (field_id, tenant_id, validity, execution_mode, confidence_level,
             ndvi_age_days, soil_age_days, weather_age_hours,
             reasons_ar, conflicts, freshness_warnings, inputs, agronomic, computed_at,
             recomputed_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8,
                $9::jsonb, $10::jsonb, $11::jsonb, $12::jsonb, $13::jsonb, NOW(), NOW())
        ON CONFLICT (field_id) DO UPDATE SET
            validity = EXCLUDED.validity,
            execution_mode = EXCLUDED.execution_mode,
            confidence_level = EXCLUDED.confidence_level,
            ndvi_age_days = EXCLUDED.ndvi_age_days,
            soil_age_days = EXCLUDED.soil_age_days,
            weather_age_hours = EXCLUDED.weather_age_hours,
            reasons_ar = EXCLUDED.reasons_ar,
            conflicts = EXCLUDED.conflicts,
            freshness_warnings = EXCLUDED.freshness_warnings,
            inputs = EXCLUDED.inputs,
            agronomic = EXCLUDED.agronomic,
            computed_at = NOW(),
            version = field_state.version + 1,
            recomputed_at = NOW()"""
        + version_guard,
        field_id,
        tenant_id,
        state["validity"],
        state["execution_mode"],
        state.get("confidence_level"),
        inputs.get("ndvi_age_days"),
        inputs.get("soil_age_days"),
        inputs.get("weather_age_hours"),
        json.dumps(state.get("reasons_ar", [])),
        json.dumps(state.get("conflicts", [])),
        json.dumps(state.get("freshness_warnings", [])),
        # With the NDVI it was computed from: ``ImageryAutomation`` finds a state whose value was
        # withdrawn or replaced since. As text, exactly the number that was read.
        json.dumps(
            inputs
            | {
                "ndvi_mean": None if _ndvi is None else str(_ndvi),
                "ndvi_date": state["remote_sensing"]["ndvi_date"],
            }
        ),
        json.dumps(state.get("agronomic")),  # الحقائق الزراعيّة (NULL إن لا إشارات)
        *version_args,
    )
    if expected_version is not None:
        if not (isinstance(status, str) and status.split()[-1:] == ["1"]):
            raise FieldStateVersionConflict(field_id, expected_version)
        return {"state": state, "changed": changed, "version": expected_version + 1}
    return {"state": state, "changed": changed}
