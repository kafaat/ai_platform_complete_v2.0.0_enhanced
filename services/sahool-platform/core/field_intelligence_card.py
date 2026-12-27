"""بطاقة ذكاء الحقل الموحَّدة (V65) — تجميع صادق لأوليّات موجودة في بطاقة قرار واحدة.

**الفجوة (تدقيق المراحل 9–15 / التقرير الخارجيّ P5+P9):** الأوليّات موجودة (حالة موحّدة،
حزمة أدلّة، ثقة، تنبيهات) لكن مبعثرة عبر ~10 بطاقات FieldView؛ لا بطاقة قرار **واحدة**
تجمع: أحدث مشهد · حالة المزوّدين · NDVI الحاليّ مقابل التاريخيّ · العجز المائيّ · المناطق
الضعيفة · التنبيهات · توصية الاستطلاع · قائمة الأدلّة · الثقة.

**الحلّ (منطق صرف، بلا I/O — قابل للاختبار حتميّاً):** مُجمِّع يأخذ مخرَج `analyze`
القائم + إشارات تكميليّة اختياريّة، ويبني البطاقة. **صدق حاسم:** كلّ قسم إمّا **حاضر
بقيمة** أو **مُعلَّم `missing` بسبب صريح** — لا اختلاق. `completeness` نسبة الأقسام الحاضرة.

لا يجلب بيانات ولا يستدعي خدمات؛ يستهلك ما هو مُمرَّر فقط (يبقى الجلب في المُنسّق/الراوتر).
"""

from __future__ import annotations

from typing import Any

from core.thresholds import (
    FROST_RISK_C,
    HEAT_STRESS_CRITICAL_DAILY_TMAX_C,
    HEAT_STRESS_DAILY_TMAX_C,
)

_SCHEMA = "sahool.field_intelligence_card/1"

# أقسام بيانات اختياريّة تدخل حساب الاكتمال (توفّر إشارة). الأقسام المُشتقّة دائمة
# الحضور (risk_alerts/confidence/scouting_recommendation) لا تُحسَب — الاكتمال يعكس
# توفّر البيانات لا المخرجات المُشتقّة.
_OPTIONAL_SECTIONS = (
    "latest_scene",
    "provider_status",
    "field_condition",
    "ndvi_vs_historical",
    "water_deficit",
    "soil_baseline",
    "weather_window",
    "terrain",
    "weak_zones",
    "evidence",
)


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _missing(reason: str) -> dict[str, Any]:
    return {"status": "missing", "reason": reason}


def _present(payload: dict[str, Any]) -> dict[str, Any]:
    return {"status": "present", **payload}


def _ndvi_vs_historical(current: Any, history: Any, *, above: float = 0.05) -> dict[str, Any]:
    cur = _num(current)
    if cur is None:
        return _missing("no_current_ndvi")
    vals = [v for v in (history or []) if _num(v) is not None] if isinstance(history, list) else []
    if len(vals) < 2:
        return _missing("insufficient_history")
    mean = sum(_num(v) for v in vals) / len(vals)  # type: ignore[misc]
    anomaly = round(cur - mean, 4)
    if anomaly > above:
        label = "above_historical"
    elif anomaly < -above:
        label = "below_historical"
    else:
        label = "near_historical"
    return _present(
        {
            "current": round(cur, 4),
            "historical_mean": round(mean, 4),
            "n_history": len(vals),
            "anomaly": anomaly,
            "label": label,
        }
    )


def _weak_zones(weak_zones: Any) -> dict[str, Any]:
    if not isinstance(weak_zones, list) or not weak_zones:
        return _missing("no_zone_data")
    weak = [
        z
        for z in weak_zones
        if isinstance(z, dict)
        and str(z.get("productivity_class", "")).lower() in {"low", "problem"}
    ]
    return _present(
        {
            "count": len(weak),
            "zone_ids": [str(z.get("zone_id")) for z in weak if z.get("zone_id") is not None],
        }
    )


def _scouting_recommendation(
    analyze: dict[str, Any], weak_section: dict[str, Any]
) -> dict[str, Any]:
    alerts = analyze.get("alerts")
    severe = 0
    if isinstance(alerts, list):
        severe = sum(
            1
            for a in alerts
            if isinstance(a, dict) and str(a.get("severity", "")).lower() in {"warning", "critical"}
        )
    weak_count = weak_section.get("count", 0) if weak_section.get("status") == "present" else 0
    if severe or weak_count:
        return _present(
            {
                "action": "scout",
                "priority": "high" if severe else "medium",
                "reason": f"{severe} alert(s), {weak_count} weak zone(s)",
            }
        )
    return _present({"action": "monitor", "priority": "low", "reason": "no active triggers"})


def _evidence(analyze: dict[str, Any]) -> dict[str, Any]:
    prov = analyze.get("provenance")
    sources: list[str] = []
    if isinstance(prov, dict):
        sources = sorted(str(k) for k in prov)
    elif isinstance(prov, list):
        sources = [str(s) for s in prov]
    if not sources:
        return _missing("no_provenance")
    return _present({"sources": sources, "count": len(sources)})


def _field_condition(truths: dict[str, Any]) -> dict[str, Any]:
    """يلخّص تشخيص الحالة المُحتسَب مسبقاً في ``operational_truths`` (ما حالة الحقل ولماذا).

    **صدق:** يعرض فقط المفاتيح الحاضرة فعلاً — الحالة الفعليّة (effective_status) وسببها،
    الحيويّة (crop_vigor)، صنف الملوحة، خطر الحرارة، اتّجاه NDVI. لا مفتاح تشخيصيّ ⇒
    ``missing`` (لا اختلاق). يُبرِز ``primary_driver`` (المُحرِّك الأساسيّ للحالة) عند تحديده
    — يُحوّل أدلّة مبعثرة في الحالة الموحّدة إلى إجابة «ما السبب؟» مرئيّة في البطاقة.
    """
    if not isinstance(truths, dict):
        return _missing("no_condition_signals")
    out: dict[str, Any] = {}
    status = truths.get("effective_status")
    if status is not None:
        out["effective_status"] = status
        if truths.get("effective_status_reason") is not None:
            out["reason"] = truths.get("effective_status_reason")
    vigor = _num(truths.get("crop_vigor"))
    if vigor is not None:
        out["crop_vigor"] = round(vigor, 3)
        if truths.get("crop_vigor_confidence") is not None:
            out["crop_vigor_confidence"] = truths.get("crop_vigor_confidence")
    if truths.get("salinity_class") is not None:
        out["salinity_class"] = truths.get("salinity_class")
        sr = _num(truths.get("salinity_risk"))
        if sr is not None:
            out["salinity_risk"] = sr
    if truths.get("critical_ece"):  # of another depth than the class, or past its age
        out["critical_ece"] = truths["critical_ece"]
    heat = _num(truths.get("heat_risk"))
    if heat is not None:
        out["heat_risk"] = heat
    if truths.get("ndvi_trend") is not None:
        out["ndvi_trend"] = truths.get("ndvi_trend")
    if not out:
        return _missing("no_condition_signals")
    # المُحرِّك الأساسيّ (لِمَ الحالة هكذا): الحالة الفعليّة إن وُجدت، وإلّا أبرز مخاطرة صريحة.
    driver = status
    if driver is None:
        if out.get("salinity_class") == "critical" or out.get("critical_ece"):
            driver = "salinity_limited"
        elif heat is not None and heat >= 0.8:
            driver = "heat_limited"
    if driver is not None:
        out["primary_driver"] = driver
    return _present(out)


def provider_status_signal(resp: dict[str, Any] | None) -> dict[str, Any]:
    """يحوّل استجابة raster ``/v1/providers/status`` إلى إشارة ``provider_status`` للبطاقة.

    منطق صرف. ``None`` (raster متعذّر) ⇒ ``{}`` فيبقى القسم missing بصدق. عند التوفّر:
    ملخّص مُوجَز (default/active/planned) — active يعكس الوصل الفعليّ لا الطموح.
    """
    if not isinstance(resp, dict):
        return {}
    active = resp.get("active")
    if not isinstance(active, list):
        return {}
    return {
        "default": resp.get("default_historical_provider"),
        "active": active,
        "planned": resp.get("planned") if isinstance(resp.get("planned"), list) else [],
    }


def soil_baseline_signal(resp: dict[str, Any] | None) -> dict[str, Any]:
    """يحوّل استجابة soil-service ``/v1/soil/soilgrids`` إلى إشارة ``soil_baseline`` للبطاقة.

    منطق صرف. ``None``/مشوّه ⇒ ``{}`` فيبقى القسم missing بصدق. عند التوفّر: صنف القوام
    (USDA) + خصائص الطبقة العلويّة (طين/رمل/طمي/pH/كربون عضويّ/CEC). **صدق:** خطّ أساس
    عالميّ 250م — ليس بديلاً عن تحليل مختبر محلّيّ (يُعلَن كتحذير في القسم).
    """
    if not isinstance(resp, dict):
        return {}
    props = resp.get("properties")
    if not isinstance(props, dict) or not props:
        return {}
    texture = resp.get("texture") if isinstance(resp.get("texture"), dict) else {}
    out: dict[str, Any] = {}
    label = texture.get("label_ar") or texture.get("key")
    if label:
        out["texture"] = label
    for k in ("clay_pct", "sand_pct", "silt_pct", "ph", "soc_pct", "cec"):
        v = _num(props.get(k))
        if v is not None:
            out[k] = v
    # CEC is shown only with its unit: SoilGrids reports mmol(c)/kg and soil-service now
    # converts to cmol(c)/kg and says so. A response without the unit leaves CEC out.
    units = resp.get("units") if isinstance(resp.get("units"), dict) else {}
    if "cec" in out:
        if units.get("cec"):
            out["cec_unit"] = units["cec"]
        else:
            del out["cec"]
    return out if out else {}


def terrain_signal(resp: dict[str, Any] | None) -> dict[str, Any]:
    """يحوّل استجابة raster ``/v1/fields/{id}/terrain`` إلى إشارة ``terrain`` للبطاقة.

    منطق صرف. ``computed=false`` (لا DEM/هندسة) أو ``None`` ⇒ ``{}`` فيبقى القسم missing
    بصدق. عند الحساب: انحدار (متوسّط/أقصى) + الاتّجاه الغالب + خطر التعرية (من
    ``agronomy``) + ارتفاع متوسّط. لا يُعيد حساب شيء — يسطّح مخرَج raster الموجود فقط.
    """
    if not isinstance(resp, dict) or not resp.get("computed"):
        return {}
    out: dict[str, Any] = {}
    slope = resp.get("slope_deg") if isinstance(resp.get("slope_deg"), dict) else {}
    mean_slope = _num(slope.get("mean"))
    max_slope = _num(slope.get("max"))
    if mean_slope is not None:
        out["mean_slope_deg"] = round(mean_slope, 1)
    if max_slope is not None:
        out["max_slope_deg"] = round(max_slope, 1)
    if resp.get("dominant_aspect"):
        out["dominant_aspect"] = resp.get("dominant_aspect")
    elev = resp.get("elevation_m") if isinstance(resp.get("elevation_m"), dict) else {}
    mean_elev = _num(elev.get("mean"))
    if mean_elev is not None:
        out["elevation_mean_m"] = round(mean_elev, 1)
    agronomy = resp.get("agronomy") if isinstance(resp.get("agronomy"), dict) else {}
    if agronomy.get("erosion_risk"):
        out["erosion_risk"] = agronomy.get("erosion_risk")
    return out if out else {}


def weather_window_signal(forecast: dict[str, Any] | None) -> dict[str, Any]:
    """يحوّل توقّع Open-Meteo (``weather_forecast_adapter``) إلى إشارة ``weather_window`` لليوم.

    منطق صرف. ``None``/بلا ``daily`` ⇒ ``{}`` فيبقى القسم missing بصدق. يعرض **دوافع اليوم
    الموضوعيّة** (ET0/حرارة عظمى-دنيا/مطر/رياح) + أعلام حرارة/صقيع من عتبات ``core.thresholds``
    المشتركة (لا عتبات مُختلَقة). **صدق:** لا يُعيد حساب توصية الرشّ/الريّ — تلك في
    ``weather_advice``/``weather_overlay`` (مصدر واحد للحقيقة، بلا تكرار).
    """
    if not isinstance(forecast, dict):
        return {}
    daily = forecast.get("daily")
    if not isinstance(daily, list) or not daily:
        return {}
    today = daily[0]
    if not isinstance(today, dict):
        return {}
    out: dict[str, Any] = {}
    date = today.get("date")
    if date:
        out["date"] = date
    tmax = _num(today.get("temp_max_c"))
    tmin = _num(today.get("temp_min_c"))
    for key, val in (
        ("et0_mm", _num(today.get("et0_mm"))),
        ("temp_max_c", tmax),
        ("temp_min_c", tmin),
        ("precipitation_mm", _num(today.get("precipitation_mm"))),
        ("wind_max_ms", _num(today.get("wind_max_ms"))),
    ):
        if val is not None:
            out[key] = val
    # أعلام من عتبات يوميّة مشتركة (لا أرقام مُختلَقة): حرارة/صقيع.
    if tmax is not None:
        if tmax >= HEAT_STRESS_CRITICAL_DAILY_TMAX_C:
            out["heat_flag"] = "critical"
        elif tmax >= HEAT_STRESS_DAILY_TMAX_C:
            out["heat_flag"] = "elevated"
        else:
            out["heat_flag"] = "normal"
    if tmin is not None:
        out["frost_flag"] = tmin < FROST_RISK_C
    # التاريخ وحده لا يكفي — نطلب دافعاً موضوعيّاً واحداً على الأقلّ.
    has_metric = any(
        k in out for k in ("et0_mm", "temp_max_c", "temp_min_c", "precipitation_mm", "wind_max_ms")
    )
    return out if has_metric else {}


def card_signals_from_approved_points(
    points: list[dict[str, Any]], current: float | None
) -> dict[str, Any]:
    """إشارات البطاقة من قراءات NDVI التي اعتمدتها raster-service، الأحدث أوّلاً.

    The scene shown is the one the newest figure was measured on: the two used to come from two
    unrelated reads. ``current`` is that figure while it still speaks for today, else ``None``.
    """
    if not points:
        return {"ndvi_unavailable": "no_approved_image"}
    newest = points[0]
    # A drone's camera and a satellite's give different figures for the same crop: the history is
    # the satellite's, and a drone's figure is not measured against it (ADR-0061).
    signals: dict[str, Any] = {
        "ndvi_history": [p["mean"] for p in points if not p.get("drone_image")]
    }
    if newest.get("drone_image"):
        signals["ndvi_unavailable"] = "newest_image_is_a_drones"
    elif current is None:
        signals["ndvi_unavailable"] = "newest_approved_image_not_current"
    else:
        signals["ndvi_current"] = current
    if newest.get("scene_id"):
        signals["latest_scene"] = {
            "scene_id": newest["scene_id"],
            "acquisition_date": newest["datetime"],
            "geometry_revision": newest.get("geometry_revision"),
            "cloud_cover": newest.get("cloud_pct"),
            "cog_ready": True,
        }
    return signals


def assemble_field_intelligence_card(
    analyze: dict[str, Any],
    *,
    latest_scene: dict[str, Any] | None = None,
    provider_status: Any = None,
    ndvi_current: Any = None,
    ndvi_history: Any = None,
    ndvi_unavailable: str | None = None,
    water_deficit: Any = None,
    soil_baseline: Any = None,
    weather_window: Any = None,
    terrain: Any = None,
    weak_zones: Any = None,
) -> dict[str, Any]:
    """يبني بطاقة ذكاء الحقل من مخرَج ``analyze`` + إشارات تكميليّة (صادق، غير جالب).

    كلّ قسم اختياريّ إمّا حاضر أو ``missing`` بسبب — لا اختلاق. ``risk_alerts``
    و``confidence`` دائماً حاضران (من ``analyze``). ``completeness`` نسبة الأقسام الحاضرة.
    """
    analyze = analyze if isinstance(analyze, dict) else {}
    truths = analyze.get("operational_truths")
    truths = truths if isinstance(truths, dict) else {}

    # NDVI الحاليّ: صريح أو من الحقائق التشغيليّة.
    cur_ndvi = ndvi_current if ndvi_current is not None else truths.get("ndvi")
    wd = water_deficit if water_deficit is not None else truths.get("water_deficit")

    sections: dict[str, Any] = {}
    sections["latest_scene"] = (
        _present(
            {
                "scene_id": latest_scene.get("scene_id"),
                "acquisition_date": latest_scene.get("acquisition_date"),
                "provider": latest_scene.get("provider"),
                "cloud_cover": latest_scene.get("cloud_cover"),
                "cog_ready": latest_scene.get("cog_ready"),
                "geometry_revision": latest_scene.get("geometry_revision"),
            }
        )
        if isinstance(latest_scene, dict) and latest_scene.get("scene_id")
        else _missing(ndvi_unavailable or "no_scene_supplied")
    )
    sections["provider_status"] = (
        _present({"providers": provider_status})
        if provider_status
        else _missing("no_provider_status_supplied")
    )
    sections["field_condition"] = _field_condition(truths)
    # Without an approved figure of today the comparison is withheld with its reason: the analysis'
    # own NDVI may be of another image than the history it would be measured against.
    sections["ndvi_vs_historical"] = (
        _missing(ndvi_unavailable)
        if ndvi_unavailable
        else _ndvi_vs_historical(cur_ndvi, ndvi_history)
    )
    sections["water_deficit"] = (
        _present({"value": _num(wd)})
        if _num(wd) is not None
        else _missing("no_water_deficit_signal")
    )
    sections["soil_baseline"] = (
        _present(
            {
                "warning": "SoilGrids ~250م — خطّ أساس عالميّ، ليس بديلاً عن تحليل مختبر محلّيّ",
                **soil_baseline,
            }
        )
        if isinstance(soil_baseline, dict) and soil_baseline
        else _missing("no_soil_baseline_supplied")
    )
    sections["weather_window"] = (
        _present(weather_window)
        if isinstance(weather_window, dict) and weather_window
        else _missing("no_weather_window_supplied")
    )
    sections["terrain"] = (
        _present(terrain)
        if isinstance(terrain, dict) and terrain
        else _missing("no_terrain_supplied")
    )
    sections["weak_zones"] = _weak_zones(weak_zones)
    sections["evidence"] = _evidence(analyze)
    sections["scouting_recommendation"] = _scouting_recommendation(analyze, sections["weak_zones"])

    # أقسام دائمة الحضور (لا تدخل الاكتمال كاختياريّة).
    alerts = analyze.get("alerts") if isinstance(analyze.get("alerts"), list) else []
    risk_alerts = {
        "count": len(alerts),
        "top_severity": _top_severity(alerts),
        "items": alerts,
    }
    confidence = {
        "value": analyze.get("confidence"),
        "reason": analyze.get("confidence_reason"),
    }

    present = [s for s in _OPTIONAL_SECTIONS if sections[s].get("status") == "present"]
    missing = [s for s in _OPTIONAL_SECTIONS if sections[s].get("status") != "present"]
    completeness = round(len(present) / len(_OPTIONAL_SECTIONS), 3)

    return {
        "schema": _SCHEMA,
        "field_id": analyze.get("field_id"),
        "generated_at": analyze.get("generated_at"),
        "sections": {**sections, "risk_alerts": risk_alerts, "confidence": confidence},
        "completeness": completeness,
        "missing_sections": missing,
    }


def _top_severity(alerts: list[Any]) -> str | None:
    order = {"info": 0, "notice": 1, "warning": 2, "critical": 3}
    best = -1
    best_label: str | None = None
    for a in alerts:
        if isinstance(a, dict):
            sev = str(a.get("severity", "")).lower()
            if order.get(sev, -1) > best:
                best = order[sev]
                best_label = sev
    return best_label
