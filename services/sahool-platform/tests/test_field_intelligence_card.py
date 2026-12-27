"""تحقّق V65 — بطاقة ذكاء الحقل الموحّدة (تجميع صادق، أقسام missing صريحة).

- كلّ قسم اختياريّ إمّا حاضر أو ``missing`` بسبب — لا اختلاق.
- NDVI الحاليّ مقابل التاريخيّ: شذوذ + تصنيف (فوق/تحت/قرب) عند توفّر تاريخ كافٍ.
- توصية الاستطلاع تتصاعد مع التنبيهات/المناطق الضعيفة.
- الاكتمال نسبة الأقسام الحاضرة؛ الأقسام المفقودة مُدرَجة.
- منطق صرف؛ يستهلك المُمرَّر فقط (لا جلب).
"""

from __future__ import annotations

from core.field_intelligence_card import (
    assemble_field_intelligence_card,
    card_signals_from_approved_points,
    provider_status_signal,
    soil_baseline_signal,
    terrain_signal,
    weather_window_signal,
)

_ANALYZE = {
    "field_id": "f-1",
    "generated_at": "2026-07-07T00:00:00Z",
    "confidence": 0.71,
    "confidence_reason": "3 live sources",
    "provenance": {"weather": {}, "soil": {}, "satellite": {}},
    "operational_truths": {"ndvi": 0.42, "water_deficit": 18.0},
    "alerts": [
        {"severity": "warning", "kind": "water_stress"},
        {"severity": "info", "kind": "note"},
    ],
}


def test_card_assembles_with_honest_missing_sections():
    card = assemble_field_intelligence_card(_ANALYZE)
    assert card["schema"] == "sahool.field_intelligence_card/1"
    assert card["field_id"] == "f-1"
    secs = card["sections"]
    # لا مشهد/حالة مزوّد مُمرَّرة ⇒ missing صريح (لا اختلاق).
    assert secs["latest_scene"]["status"] == "missing"
    assert secs["provider_status"]["status"] == "missing"
    # NDVI حاضر لكن بلا تاريخ ⇒ missing (insufficient_history).
    assert secs["ndvi_vs_historical"]["status"] == "missing"
    # العجز المائيّ من الحقائق التشغيليّة ⇒ حاضر.
    assert secs["water_deficit"]["status"] == "present"
    assert secs["water_deficit"]["value"] == 18.0
    assert "latest_scene" in card["missing_sections"]


def test_ndvi_vs_historical_labels_anomaly():
    card = assemble_field_intelligence_card(
        _ANALYZE, ndvi_current=0.70, ndvi_history=[0.40, 0.42, 0.41]
    )
    nvh = card["sections"]["ndvi_vs_historical"]
    assert nvh["status"] == "present"
    assert nvh["label"] == "above_historical"
    assert nvh["anomaly"] > 0
    assert nvh["n_history"] == 3


def test_below_and_near_historical_labels():
    below = assemble_field_intelligence_card(
        _ANALYZE, ndvi_current=0.20, ndvi_history=[0.45, 0.46, 0.44]
    )["sections"]["ndvi_vs_historical"]
    assert below["label"] == "below_historical"
    near = assemble_field_intelligence_card(
        _ANALYZE, ndvi_current=0.43, ndvi_history=[0.42, 0.43, 0.44]
    )["sections"]["ndvi_vs_historical"]
    assert near["label"] == "near_historical"


def test_latest_scene_and_provider_status_present_when_supplied():
    scene = {
        "scene_id": "S2_X",
        "acquisition_date": "2026-07-01T08:00:00Z",
        "provider": "element84",
        "cloud_cover": 4.0,
        "cog_ready": True,
    }
    card = assemble_field_intelligence_card(
        _ANALYZE, latest_scene=scene, provider_status={"element84": "active"}
    )
    assert card["sections"]["latest_scene"]["status"] == "present"
    assert card["sections"]["latest_scene"]["acquisition_date"] == "2026-07-01T08:00:00Z"
    assert card["sections"]["provider_status"]["status"] == "present"


def test_weak_zones_and_scouting_escalation():
    zones = [
        {"zone_id": "pz-low-1", "productivity_class": "low"},
        {"zone_id": "pz-high-1", "productivity_class": "high"},
    ]
    card = assemble_field_intelligence_card(_ANALYZE, weak_zones=zones)
    wz = card["sections"]["weak_zones"]
    assert wz["status"] == "present" and wz["count"] == 1 and wz["zone_ids"] == ["pz-low-1"]
    scout = card["sections"]["scouting_recommendation"]
    # تنبيه warning + منطقة ضعيفة ⇒ استطلاع عالي الأولويّة.
    assert scout["action"] == "scout" and scout["priority"] == "high"


def test_risk_alerts_and_confidence_always_present():
    card = assemble_field_intelligence_card(_ANALYZE)
    ra = card["sections"]["risk_alerts"]
    assert ra["count"] == 2 and ra["top_severity"] == "warning"
    assert card["sections"]["confidence"]["value"] == 0.71


def test_completeness_increases_with_more_signals():
    bare = assemble_field_intelligence_card({"field_id": "f"})["completeness"]
    rich = assemble_field_intelligence_card(
        _ANALYZE,
        latest_scene={"scene_id": "s"},
        provider_status={"element84": "active"},
        ndvi_current=0.5,
        ndvi_history=[0.4, 0.41],
        weak_zones=[{"zone_id": "z", "productivity_class": "low"}],
    )["completeness"]
    assert rich > bare


def test_empty_analyze_does_not_crash():
    card = assemble_field_intelligence_card({})
    assert card["completeness"] == 0.0
    assert card["sections"]["confidence"]["value"] is None
    assert card["sections"]["risk_alerts"]["count"] == 0


def test_field_condition_missing_without_diagnostic_truths():
    # صدق: _ANALYZE يحمل ndvi/water_deficit فقط (لا مفاتيح تشخيصيّة) ⇒ missing صريح.
    card = assemble_field_intelligence_card(_ANALYZE)
    assert card["sections"]["field_condition"]["status"] == "missing"
    assert card["sections"]["field_condition"]["reason"] == "no_condition_signals"


def test_field_condition_surfaces_precomputed_diagnosis():
    analyze = {
        "field_id": "f-2",
        "operational_truths": {
            "effective_status": "salinity_limited",
            "effective_status_reason": "ملوحة حرجة تحكم الحالة",
            "crop_vigor": 0.383,
            "crop_vigor_confidence": "medium",
            "salinity_class": "critical",
            "salinity_risk": 0.75,
            "heat_risk": 0.4,
            "ndvi_trend": "decreasing",
        },
    }
    fc = assemble_field_intelligence_card(analyze)["sections"]["field_condition"]
    assert fc["status"] == "present"
    assert fc["effective_status"] == "salinity_limited"
    assert fc["primary_driver"] == "salinity_limited"  # المُحرِّك = الحالة الفعليّة
    assert fc["salinity_class"] == "critical" and fc["salinity_risk"] == 0.75
    assert fc["crop_vigor"] == 0.383 and fc["ndvi_trend"] == "decreasing"


def test_field_condition_infers_driver_from_risk_when_no_status():
    # لا effective_status لكن ملوحة حرجة ⇒ يُستنتَج المُحرِّك (صدق: من دليل حاضر لا تخمين).
    analyze = {"operational_truths": {"salinity_class": "critical", "salinity_risk": 0.9}}
    fc = assemble_field_intelligence_card(analyze)["sections"]["field_condition"]
    assert fc["status"] == "present" and fc["primary_driver"] == "salinity_limited"
    # حرارة شديدة بلا حالة ⇒ heat_limited.
    hot = assemble_field_intelligence_card({"operational_truths": {"heat_risk": 0.85}})["sections"][
        "field_condition"
    ]
    assert hot["primary_driver"] == "heat_limited"


# ── P1 cross-service: خطّ أساس التربة SoilGrids (منطق صرف + سقوط آمن) ──────────────
def test_soil_baseline_signal_from_soilgrids_response():
    resp = {
        "source": "soilgrids",
        "properties": {
            "clay_pct": 22.5,
            "sand_pct": 40.0,
            "silt_pct": 37.5,
            "ph": 7.4,
            "soc_pct": 1.2,
            "cec": 18.0,
        },
        "texture": {"key": "loam", "label_ar": "طَفال"},
    }
    sig = soil_baseline_signal(resp)
    assert sig["texture"] == "طَفال" and sig["clay_pct"] == 22.5 and sig["ph"] == 7.4
    card = assemble_field_intelligence_card({"field_id": "f"}, soil_baseline=sig)
    sb = card["sections"]["soil_baseline"]
    assert sb["status"] == "present" and sb["clay_pct"] == 22.5
    # صدق: تحذير خطّ الأساس 250م حاضر (ليس بديل مختبر).
    assert "250" in sb["warning"]


def test_soil_baseline_cec_travels_only_with_its_unit():
    # Measured on main: SoilGrids CEC reached the card in mmol(c)/kg, unlabelled, next to
    # lab CEC in cmol(c)/kg (10x apart). soil-service now converts and names the unit.
    props = {"clay_pct": 22.5, "cec": 18.0}
    labelled = soil_baseline_signal({"properties": props, "units": {"cec": "cmol(c)/kg"}})
    assert labelled["cec"] == 18.0 and labelled["cec_unit"] == "cmol(c)/kg"
    unlabelled = soil_baseline_signal({"properties": {**props, "cec": 180.0}})
    assert "cec" not in unlabelled and unlabelled["clay_pct"] == 22.5


def test_soil_baseline_signal_honest_when_unavailable():
    # soil-service متعذّر (None)/مشوّه ⇒ {} ⇒ القسم يبقى missing بصدق (لا اختلاق).
    assert soil_baseline_signal(None) == {}
    assert soil_baseline_signal({"error": "soilgrids_unavailable"}) == {}
    assert soil_baseline_signal({"properties": {}}) == {}
    card = assemble_field_intelligence_card(
        {"field_id": "f"}, soil_baseline=soil_baseline_signal(None)
    )
    assert card["sections"]["soil_baseline"]["status"] == "missing"
    assert card["sections"]["soil_baseline"]["reason"] == "no_soil_baseline_supplied"


# ── P1 cross-service: تضاريس الحقل (raster DEM) — منطق صرف + سقوط آمن ──────────────
def test_terrain_signal_flattens_raster_terrain_response():
    resp = {
        "computed": True,
        "source": "dem",
        "elevation_m": {"min": 1032.0, "mean": 1048.4, "max": 1079.0},
        "slope_deg": {"min": 0.4, "mean": 4.83, "max": 12.61},
        "dominant_aspect": "جنوب شرق",
        "agronomy": {"erosion_risk": "medium", "recommended_actions": ["..."]},
    }
    sig = terrain_signal(resp)
    assert sig["mean_slope_deg"] == 4.8 and sig["max_slope_deg"] == 12.6
    assert sig["dominant_aspect"] == "جنوب شرق" and sig["erosion_risk"] == "medium"
    assert sig["elevation_mean_m"] == 1048.4
    card = assemble_field_intelligence_card({"field_id": "f"}, terrain=sig)
    assert card["sections"]["terrain"]["status"] == "present"
    assert card["sections"]["terrain"]["erosion_risk"] == "medium"


def test_terrain_signal_honest_when_not_computed():
    # صدق: raster يُرجِع computed=false (لا DEM/هندسة) ⇒ {} ⇒ القسم missing (لا اختلاق).
    assert terrain_signal(None) == {}
    assert terrain_signal({"computed": False, "source": "dem-not-configured"}) == {}
    assert terrain_signal({"computed": True}) == {}  # لا حقول انحدار/ارتفاع ⇒ فارغ
    card = assemble_field_intelligence_card(
        {"field_id": "f"}, terrain=terrain_signal({"computed": False})
    )
    assert card["sections"]["terrain"]["status"] == "missing"
    assert card["sections"]["terrain"]["reason"] == "no_terrain_supplied"


# ── P1 cross-service: نافذة الطقس (Open-Meteo) — منطق صرف + عتبات مشتركة ───────────
def test_weather_window_signal_surfaces_drivers_and_flags():
    forecast = {
        "source": "open-meteo",
        "daily": [
            {
                "date": "2026-07-07",
                "temp_max_c": 41.0,  # ≥40 ⇒ حرارة حرجة (عتبة مشتركة).
                "temp_min_c": 24.0,
                "precipitation_mm": 0.0,
                "et0_mm": 7.2,
                "wind_max_ms": 3.1,
            },
            {"date": "2026-07-08", "temp_max_c": 30.0},
        ],
    }
    sig = weather_window_signal(forecast)
    assert sig["date"] == "2026-07-07" and sig["et0_mm"] == 7.2 and sig["wind_max_ms"] == 3.1
    assert sig["heat_flag"] == "critical" and sig["frost_flag"] is False
    card = assemble_field_intelligence_card({"field_id": "f"}, weather_window=sig)
    assert card["sections"]["weather_window"]["status"] == "present"
    assert card["sections"]["weather_window"]["heat_flag"] == "critical"


def test_weather_window_heat_and_frost_flag_boundaries():
    elevated = weather_window_signal({"daily": [{"temp_max_c": 36.0, "temp_min_c": 10.0}]})
    assert elevated["heat_flag"] == "elevated" and elevated["frost_flag"] is False
    frosty = weather_window_signal({"daily": [{"temp_max_c": 12.0, "temp_min_c": 1.0}]})
    assert frosty["heat_flag"] == "normal" and frosty["frost_flag"] is True


def test_weather_window_honest_when_unavailable():
    # توقّع متعذّر (None)/بلا daily/بلا دافع موضوعيّ ⇒ {} ⇒ القسم missing بصدق.
    assert weather_window_signal(None) == {}
    assert weather_window_signal({"daily": []}) == {}
    assert weather_window_signal({"daily": [{"date": "2026-07-07"}]}) == {}  # تاريخ وحده لا يكفي
    card = assemble_field_intelligence_card(
        {"field_id": "f"}, weather_window=weather_window_signal(None)
    )
    assert card["sections"]["weather_window"]["status"] == "missing"
    assert card["sections"]["weather_window"]["reason"] == "no_weather_window_supplied"


# ── تغذية البطاقة من القراءات التي اعتمدتها raster-service (منطق صرف) ──────────────
_POINTS = [
    {"mean": 0.62, "datetime": "2026-07-01", "scene_id": "S2_X", "cloud_pct": 4.0},
    {"mean": 0.55, "datetime": "2026-06-20", "scene_id": "S2_W", "cloud_pct": 0.0},
]


def test_the_scene_shown_is_the_one_the_newest_figure_was_measured_on():
    sig = card_signals_from_approved_points(_POINTS, 0.62)
    assert sig["ndvi_current"] == 0.62 and sig["ndvi_history"] == [0.62, 0.55]
    card = assemble_field_intelligence_card({"field_id": "f"}, **sig)
    scene = card["sections"]["latest_scene"]
    assert (scene["scene_id"], scene["acquisition_date"]) == ("S2_X", "2026-07-01")
    assert card["sections"]["ndvi_vs_historical"]["current"] == 0.62


def test_an_old_figure_is_not_compared_and_no_other_one_takes_its_place():
    # The analysis carries an NDVI of its own; it may be of another image than this history.
    analysis = {"field_id": "f", "operational_truths": {"ndvi": 0.9}}
    sig = card_signals_from_approved_points(_POINTS, None)
    sections = assemble_field_intelligence_card(analysis, **sig)["sections"]
    assert sections["ndvi_vs_historical"] == {
        "status": "missing",
        "reason": "newest_approved_image_not_current",
    }
    assert sections["latest_scene"]["acquisition_date"] == "2026-07-01"


def test_a_drones_figure_is_neither_history_nor_measured_against_it():
    drone = {"mean": 0.8, "scene_id": "flight-1", "cloud_pct": None, "drone_image": True}
    older = {"mean": 0.5, "datetime": "2026-06-10", "scene_id": "S2_V", "cloud_pct": 1.0}

    behind = card_signals_from_approved_points(
        [_POINTS[0], drone | {"datetime": "2026-06-25"}, older], 0.62
    )
    assert behind["ndvi_history"] == [0.62, 0.5]
    section = assemble_field_intelligence_card({"field_id": "f"}, **behind)["sections"]
    assert section["ndvi_vs_historical"]["historical_mean"] == 0.56

    newest = card_signals_from_approved_points(
        [drone | {"datetime": "2026-07-05"}, _POINTS[0], older], 0.8
    )
    sections = assemble_field_intelligence_card({"field_id": "f"}, **newest)["sections"]
    assert sections["ndvi_vs_historical"] == {
        "status": "missing",
        "reason": "newest_image_is_a_drones",
    }
    # It is still the newest evidence of the field, and shown as such.
    assert sections["latest_scene"]["scene_id"] == "flight-1"


def test_no_approved_image_is_said_in_both_sections():
    analysis = {"field_id": "f", "operational_truths": {"ndvi": 0.9}}
    sig = card_signals_from_approved_points([], None)
    sections = assemble_field_intelligence_card(analysis, **sig)["sections"]
    for name in ("latest_scene", "ndvi_vs_historical"):
        assert sections[name] == {"status": "missing", "reason": "no_approved_image"}


# ── P1 cross-service: provider_status من استجابة raster (منطق صرف + سقوط آمن) ──────
def test_provider_status_signal_from_raster_response():
    resp = {
        "default_historical_provider": "element84",
        "active": ["element84", "cdse", "local_cog"],
        "planned": ["wapor", "nasa_hls"],
    }
    sig = provider_status_signal(resp)
    assert sig["default"] == "element84"
    assert "element84" in sig["active"] and "wapor" in sig["planned"]
    # مُغذّى ⇒ قسم provider_status حاضر في البطاقة.
    card = assemble_field_intelligence_card({"field_id": "f"}, provider_status=sig)
    assert card["sections"]["provider_status"]["status"] == "present"


def test_provider_status_signal_honest_when_raster_unavailable():
    # raster متعذّر (None) أو استجابة مشوّهة ⇒ {} ⇒ القسم يبقى missing بصدق (لا اختلاق).
    assert provider_status_signal(None) == {}
    assert provider_status_signal({"nope": 1}) == {}
    card = assemble_field_intelligence_card(
        {"field_id": "f"}, provider_status=provider_status_signal(None)
    )
    assert card["sections"]["provider_status"]["status"] == "missing"
