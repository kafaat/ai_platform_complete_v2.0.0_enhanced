"""اختبارات محرّك القرار الزراعي الموحّد (offline) — `api/decision_engine.py`.

محرّك القرار منسّق نقيّ (orchestrator) بلا قاعدة بيانات ولا شبكة: يأخذ موقعاً
(اسم محافظة/مديريّة أو إحداثيّات GPS) + بيانات تربة/مساحة اختياريّة، ويستدعي
الوحدات الموجودة (الأقاليم/الجيو/الدليل العالمي/المخاطر/البستان…) ليجمعها في
قرار واحد. هذه الاختبارات تتحقّق من تدفّق القرار وفروعه وعتباته على قيم
حقيقيّة مشتقّة من منطق الوحدات نفسها — لا أرقام مُختلقة.
"""

import pytest
from api.decision_engine import (
    _build_summary,
    _load_jawf_climate_ref,
    decide_for_location,
)

pytestmark = pytest.mark.unit


# ─── المدخلات المفقودة / غير الصالحة ──────────────────────────────


def test_no_input_returns_unsupported_with_message():
    r = decide_for_location()
    assert r["supported"] is False
    assert "أدخل موقعاً" in r["message_ar"]
    # لا يُبنى قرار حين لا موقع
    assert "decision_summary_ar" not in r


def test_gps_outside_yemen_bounds_unsupported():
    # خارج صناديق اليمن (lat 12-19.5, lon 42-54.5) → غير مدعوم
    r = decide_for_location(lat=0.0, lon=0.0)
    assert r["supported"] is False
    assert "message_ar" in r
    assert "decision_summary_ar" not in r


def test_unknown_location_name_needs_clarification():
    # اسم غير معروف يمرّ عبر identify_zone_v2 (supported=False) فيُعاد كطلب توضيح
    r = decide_for_location(location="بلد مجهول جدا لا وجود له")
    assert r["supported"] is False
    assert "needs_clarification_ar" in r


def test_multizone_governorate_name_without_elevation_needs_clarification():
    # تعز محافظة متعدّدة الأقاليم: الاسم وحده لا يكفي بلا ارتفاع/مديريّة
    r = decide_for_location(location="تعز")
    assert r["supported"] is False
    assert "needs_clarification_ar" in r
    assert "تعز" in r["needs_clarification_ar"]
    # أمثلة المديريّات تُعاد لإرشاد المزارع
    assert isinstance(r["example_districts_ar"], dict)
    assert r["example_districts_ar"]["المخا"] == "tihama"


# ─── المسار السعيد: تحديد بالاسم (إقليم أحاديّ) ────────────────────


def test_name_based_central_highlands_happy_path():
    # صنعاء → central_highlands (غير صحراوي → لا دليل عالمي)
    r = decide_for_location(location="صنعاء")
    assert r["supported"] is True
    assert r["location_ar"]["method"] == "اسم"
    assert r["location_ar"]["input_ar"] == "صنعاء"
    # The upper end of a 200–400 mm annual range cannot establish rainfed supply.
    assert r["rainfed_possible"] is None
    assert "غير محسومة" in r["water_strategy_ar"]
    assert isinstance(r["suited_crops_ar"], list) and r["suited_crops_ar"]
    # central_highlands ليس صحراويّاً داخليّاً ⇒ لا دليل عالمي ولا بستان
    assert "global_evidence_ar" not in r
    assert "mixed_orchard_ar" not in r
    assert "actual_climate_data_ar" not in r
    # ④ ساعات البرودة: central tmin=5 ⇒ 700 ساعة
    assert r["chill_hours_ar"]["estimated"] == 700
    # المخاطر العالية لـ central_highlands تتضمّن الصقيع الشتوي
    assert "seasonal_risks_ar" in r
    assert any("صقيع" in h for h in r["seasonal_risks_ar"]["high_severity_ar"])


def test_name_based_district_inside_multizone_resolves_directly():
    # سيئون مديريّة داخل حضرموت ⇒ eastern_plateau (صحراوي داخلي ⇒ دليل عالمي)
    r = decide_for_location(location="سيئون")
    assert r["supported"] is True
    assert "global_evidence_ar" in r
    # eastern_plateau: tmin=20 ⇒ لا برودة كافية (0 ساعة)
    assert r["chill_hours_ar"]["estimated"] == 0


def test_steps_and_disclaimer_present_on_success():
    r = decide_for_location(location="صنعاء")
    # خطوتان على الأقلّ (① تحديد الإقليم، ② المحاصيل) + ④ المخاطر = ثلاث خطوات
    assert len(r["steps_ar"]) >= 3
    assert r["steps_ar"][0].startswith("①")
    assert "disclaimer_ar" in r
    # الإجراءات التالية ثابتة (4 بنود)
    assert len(r["next_actions_ar"]) == 4


# ─── المسار السعيد: تحديد بالإحداثيّات (GPS) + الصحراء الداخليّة ─────


def test_gps_inland_desert_full_decision():
    # الجوف (16.0N, 45.5E) ارتفاع 1100م ⇒ inland_desert
    r = decide_for_location(lat=16.0, lon=45.5, elevation_m=1100)
    assert r["supported"] is True
    assert r["location_ar"]["method"] == "GPS"
    assert r["location_ar"]["governorate_ar"] == "الجوف"
    # ② الصحراء الداخليّة: زراعة مرويّة ضروريّة (مطر ≤100 < 400)
    assert r["rainfed_possible"] is False
    # ③ الدليل العالمي ينطبق على الصحراء الداخليّة فقط
    assert "global_evidence_ar" in r
    assert "النخيل" in r["global_evidence_ar"]["strategic_crops_ar"]
    # التصنيف الاستراتيجي: أعلى فئتين فقط
    assert len(r["strategic_tiers_ar"]) == 2
    assert "أساسي استراتيجي" in r["strategic_tiers_ar"]
    assert "mixed_orchard_ar" not in r
    assert "مساحة" in r["orchard_note_ar"]
    # طبقات الفرص عالية القيمة + التصديريّة
    assert "high_value_opportunities_ar" in r
    assert "niche_export_opportunities_ar" in r


def test_gps_inland_desert_attaches_actual_climate_reference(monkeypatch):
    # inland_desert ⇒ يُرفق ملخّص طقس الجوف الفعلي. ملفّ المرجع مُولَّد ضمن data/
    # (مُتجاهَل في git) فقد يغيب — نحقن قيمة معروفة كي يكون الاختبار حتميّاً ويختبر
    # منطق الإرفاق نفسه لا توفّر الملف.
    import api.decision_engine as de

    fake_ref = {
        "annual_rainfall_mm": 80.4,
        "heat_stress_days_per_year": 118,
        "temp_max_record": 50.7,
        "temp_min_record": 1.0,
        "source": "NASA POWER (2019–2023)",
    }
    monkeypatch.setattr(de, "_load_jawf_climate_ref", lambda: fake_ref)
    r = de.decide_for_location(lat=16.0, lon=45.5, elevation_m=1100)
    assert "actual_climate_data_ar" in r
    acd = r["actual_climate_data_ar"]
    assert acd["annual_rainfall_mm"] == fake_ref["annual_rainfall_mm"]
    assert acd["heat_stress_days_per_year"] == fake_ref["heat_stress_days_per_year"]
    # النصّ يدمج سجلّ الحرارة الفعلي
    assert str(fake_ref["temp_max_record"]) in acd["temp_record_ar"]
    assert "④ قُيّمت المخاطر الموسميّة + ساعات البرودة" in r["steps_ar"]


def test_gps_inland_desert_chill_zero_and_high_risks():
    r = decide_for_location(lat=16.0, lon=45.5, elevation_m=1100)
    # inland tmin=20 ⇒ 0 ساعة برودة
    assert r["chill_hours_ar"]["estimated"] == 0
    # خطران عاليان موثّقان للصحراء الداخليّة (حرّ مدمّر + جفاف ممتدّ)
    assert len(r["seasonal_risks_ar"]["high_severity_ar"]) == 2


def test_gps_multizone_warning_when_no_elevation():
    # تعز محافظة متعدّدة الأقاليم: GPS بلا ارتفاع ⇒ تنبيه + لا يزال مدعوماً
    r = decide_for_location(lat=13.6, lon=44.0)
    assert r["supported"] is True
    assert "location_warning_ar" in r
    assert "تعز" in r["location_warning_ar"]


@pytest.mark.parametrize("area", [1.0, 20.0])
def test_area_scales_geometry_only_and_never_approves_the_mix(area):
    from api.orchard_planner import mixed_orchard_plan

    decision = decide_for_location(lat=16.0, lon=45.5, elevation_m=1100, area_ha=area)
    assert decision["supported"] is True
    assert decision["chill_hours_ar"]["estimated"] == 0
    assert "mixed_orchard_ar" not in decision
    assert "البرودة" in decision["orchard_note_ar"]
    plan = mixed_orchard_plan(area)
    assert len(plan["blocks"]) == 3
    assert plan["blocks"][0]["trees"] == 200 * area


# ─── الخطوة ٥: فحص التربة (تنبيهات ملوحة/قلويّة) ───────────────────


def test_soil_ph_only_adds_field_fit_note_no_salinity():
    r = decide_for_location(location="صنعاء", soil_ph=6.5)
    assert "field_fit_note_ar" in r
    assert "pH=6.5" in r["field_fit_note_ar"]
    # pH=6.5 < 7.8 و EC غير مُمرّر ⇒ لا تنبيهات
    assert "salinity_alert_ar" not in r
    assert "alkalinity_alert_ar" not in r


def test_high_salinity_triggers_alert_at_threshold():
    # العتبة EC>=4
    r = decide_for_location(location="صنعاء", soil_ec_dsm=4.0)
    assert "salinity_alert_ar" in r
    assert "EC=4.0" in r["salinity_alert_ar"]


def test_salinity_below_threshold_no_alert():
    r = decide_for_location(location="صنعاء", soil_ec_dsm=3.9)
    assert "field_fit_note_ar" in r
    assert "salinity_alert_ar" not in r


def test_high_alkalinity_triggers_alert_at_threshold():
    # العتبة pH>=7.8
    r = decide_for_location(location="صنعاء", soil_ph=7.8)
    assert "alkalinity_alert_ar" in r
    assert "pH=7.8" in r["alkalinity_alert_ar"]


def test_alkalinity_below_threshold_no_alert():
    r = decide_for_location(location="صنعاء", soil_ph=7.7)
    assert "alkalinity_alert_ar" not in r


def test_sunaydar_guidance_only_for_inland_desert_alkaline():
    # قلويّة عالية + inland_desert ⇒ إرشاد السنيدار الحكومي
    inland = decide_for_location(lat=16.0, lon=45.5, elevation_m=1100, soil_ph=8.2)
    assert "alkalinity_alert_ar" in inland
    assert "sunaydar_guidance_ar" in inland
    # قلويّة عالية لكن إقليم غير صحراوي داخلي ⇒ لا إرشاد سنيدار
    central = decide_for_location(location="صنعاء", soil_ph=8.2)
    assert "alkalinity_alert_ar" in central
    assert "sunaydar_guidance_ar" not in central


def test_soil_step_appended_when_soil_provided():
    r = decide_for_location(location="صنعاء", soil_ec_dsm=5.0)
    assert any(s.startswith("⑤") for s in r["steps_ar"])


# ─── الخطوة ٦: اعتبار المساحة (عتبات الحجم) ────────────────────────


def test_area_small_field_note():
    r = decide_for_location(location="صنعاء", area_ha=1.5)
    assert "1.5 هكتار" in r["area_note_ar"]
    assert "صغير" in r["area_note_ar"]
    assert any(s.startswith("⑥") for s in r["steps_ar"])


def test_area_medium_field_note():
    # 2 <= area <= 50 ⇒ متوسّط
    r = decide_for_location(location="صنعاء", area_ha=25.0)
    assert "متوسّط" in r["area_note_ar"]


def test_area_large_field_note():
    r = decide_for_location(location="صنعاء", area_ha=60.0)
    assert "كبير" in r["area_note_ar"]


def test_area_boundary_two_is_medium():
    # area_ha == 2 ليست < 2 ولا > 50 ⇒ متوسّط
    r = decide_for_location(location="صنعاء", area_ha=2.0)
    assert "متوسّط" in r["area_note_ar"]


def test_no_optional_inputs_skips_soil_and_area():
    r = decide_for_location(location="صنعاء")
    assert "field_fit_note_ar" not in r
    assert "area_note_ar" not in r


# ─── _build_summary: المنطق المباشر ────────────────────────────────


def _zone_inputs(zone_key, ec=None):
    from api.agro_climate_zones import suited_for_zone
    from api.climate_analogs import analogs_for_zone
    from api.seasonal_risk import chill_hours_estimate

    return (
        zone_key,
        suited_for_zone(zone_key),
        analogs_for_zone(zone_key),
        chill_hours_estimate(zone_key),
        ec,
    )


def test_build_summary_inland_desert_full_clauses():
    zk, suited, analogs, chill, _ = _zone_inputs("inland_desert")
    summary = _build_summary(zk, suited, analogs, chill, 5.0)
    assert summary.endswith(".")
    # محاصيل صحراويّة استراتيجيّة (analogs applicable)
    assert "صحراويّة أخرى للمقارنة فقط" in summary
    # chill==0 ⇒ تجنّب أشجار البرودة
    assert "تفاح" in summary
    # rainfed مستحيل ⇒ الريّ ضروري
    assert "الريّ ضروري" in summary
    # ec>=4 ⇒ راعِ الملوحة
    assert "الملوحة" in summary


def test_build_summary_central_highlands_uncertain_rain_and_chill_shortfall():
    zk, suited, analogs, chill, _ = _zone_inputs("central_highlands", ec=None)
    summary = _build_summary(zk, suited, analogs, chill, None)
    assert summary.endswith(".")
    # central ليس صحراويّاً داخليّاً ⇒ لا جملة استراتيجيّة صحراويّة
    assert "صحراويّة استراتيجيّة" not in summary
    assert "التفاح (800)" in summary
    assert "كفاية المطر غير محسومة" in summary
    assert "الريّ ضروري" not in summary
    # ec=None ⇒ لا جملة ملوحة
    assert "راعِ الملوحة" not in summary
    assert summary.startswith("مرشّحات إقليمية تحتاج فحص الحقل")


def test_build_summary_lists_top_four_crops():
    zk, suited, analogs, chill, _ = _zone_inputs("inland_desert")
    summary = _build_summary(zk, suited, analogs, chill, None)
    crops = suited["suited_crops_ar"]
    # يذكر أوّل محصول، ولا يذكر الخامس (يقتصر على [:4])
    assert crops[0] in summary
    if len(crops) >= 5:
        assert crops[4] not in summary


def test_decision_summary_matches_build_summary():
    # decision_summary_ar في النتيجة = نفس مخرج _build_summary بنفس المدخلات
    r = decide_for_location(lat=16.0, lon=45.5, elevation_m=1100, soil_ec_dsm=5.0)
    zk, suited, analogs, chill, _ = _zone_inputs("inland_desert")
    expected = _build_summary(zk, suited, analogs, chill, 5.0)
    assert r["decision_summary_ar"] == expected


# ─── _load_jawf_climate_ref: قارئ ملف المرجع ───────────────────────


def test_load_jawf_climate_ref_resilient_contract():
    # عقد القارئ: ملفّ المرجع مُولَّد تحت data/ (مُتجاهَل في git) فقد يغيب في CI/النشر.
    # يجب أن يُرجِع dict إن وُجد، None إن غاب — بلا استثناء أبداً (تدهور رشيق).
    # القيم الموثّقة تُتحقَّق فقط حين يتوفّر الملف (محليّاً) — لا نعتمد توفّره.
    ref = _load_jawf_climate_ref()
    assert ref is None or isinstance(ref, dict)
    if ref is not None:
        assert ref["annual_rainfall_mm"] == 80.4
        assert ref["heat_stress_days_per_year"] == 118
        assert ref["temp_max_record"] == 50.7
        assert ref["temp_min_record"] == 1.0
        assert "NASA POWER" in ref["source"]


@pytest.mark.parametrize("place", ["", " ", "ال", "الحد", "حج", "ب", "بإبصار", "تعز عدن"])
def test_fragments_and_conflicting_names_do_not_select_a_zone(place):
    from api.agro_climate_zones import identify_zone, identify_zone_v2

    for identify in (identify_zone, identify_zone_v2):
        assert identify(place)["supported"] is False


@pytest.mark.parametrize(
    ("gov", "city", "zone", "elevation", "alt_zone"),
    [
        ("الحديدة", "مدينة الحديدة", "tihama", 1800, "western_highlands"),
        ("حجة", "مدينة حجة", "western_highlands", 30, "tihama"),
        ("حضرموت", "المكلا", "southern_coast", 800, "eastern_plateau"),
    ],
)
def test_governorate_is_not_its_capital(gov, city, zone, elevation, alt_zone):
    from api.agro_climate_zones import identify_zone_v2

    for name in (gov, f"محافظة {gov}"):
        assert identify_zone_v2(name)["multi_zone"] is True
        assert identify_zone_v2(name, elevation)["zone"] == alt_zone
    assert identify_zone_v2(city)["zone"] == zone
    assert identify_zone_v2("حجة، مديرية عبس")["zone"] == "tihama"


def test_rainfed_uncertainty_propagates_to_geo_and_explanations():
    from api.agro_climate_zones import suited_for_zone
    from api.decision_explainer import offline_explanation
    from api.geo_zone_locator import locate_and_recommend

    central = suited_for_zone("central_highlands")
    geo = locate_and_recommend(15.35, 44.2, 2300)["recommendation_ar"]
    decision = decide_for_location(location="صنعاء")
    assert geo["rainfed_possible"] is central["rainfed_possible"] is None
    assert geo["water_note_ar"] == central["water_note_ar"] == decision["water_strategy_ar"]
    assert central["water_note_ar"] in offline_explanation(decision)
    assert "أمطار كافية" not in suited_for_zone("western_highlands")["water_note_ar"]
    assert "الريّ ضروري" not in offline_explanation(decision)


def test_chill_thresholds_drive_the_arabic_verdict_and_candidate_list():
    from api.seasonal_risk import chill_hours_estimate, stage_risk_check

    ref = chill_hours_estimate("central_highlands")
    assert ref["estimated_chill_hours"] == 700
    assert ref["can_satisfy"]["التفاح"] is False
    assert "التفاح (800)" in ref["verdict_ar"] and "دون" in ref["verdict_ar"]
    assert ref["crops_chill_requirement"]["العنب"] == 100
    assert ref["threshold_set"] == "regional_chill_examples_v1"
    assert ref["evidence_role"] == "context_only"
    assert stage_risk_check("tihama", "")["supported"] is False
    assert stage_risk_check("tihama", "غير معروف")["supported"] is False
    assert "التفاح" not in str(decide_for_location(location="إب")["suited_crops_ar"])
    assert "العنب" not in str(decide_for_location(location="الجوف")["suited_crops_ar"])


@pytest.mark.parametrize("area", [None, 0, -1, float("nan"), float("inf")])
def test_orchard_requires_real_area(area):
    from api.orchard_planner import mixed_orchard_plan, orchard_economics_note

    assert not mixed_orchard_plan(area)["supported"]
    assert not orchard_economics_note(area)["supported"]
    d = decide_for_location(location="الجوف", area_ha=area)
    assert "mixed_orchard_ar" not in d and "area_note_ar" not in d


@pytest.mark.parametrize(
    "mix", [{}, {"لا يوجد": 1}, {"اللوز": -1, "الفستق": 2}, {"اللوز": float("nan")}]
)
def test_invalid_orchard_mix_does_not_fall_back_to_default(mix):
    from api.orchard_planner import mixed_orchard_plan

    assert mixed_orchard_plan(1, mix)["supported"] is False


def test_orchard_is_only_a_geometry_and_economics_example():
    from api.orchard_planner import mixed_orchard_plan, orchard_economics_note

    plan = mixed_orchard_plan(1.0)
    econ = orchard_economics_note(1.0)
    assert plan["evidence_role"] == econ["evidence_role"] == "illustrative_only"
    assert plan["is_recommendation"] is econ["is_recommendation"] is False
    for block in plan["blocks"]:
        x, y = map(float, block["spacing_m"].split("×"))
        assert block["trees"] == int(10000 * block["area_ha"] / (x * y))
    assert "ppm" not in plan["irrigation_ar"] and "dS/m" in plan["irrigation_ar"]
    stages = econ["annual_income_stages_ar"]
    assert stages[0]["usd_range"] == [0, 0]
    years = []
    for stage in stages:
        start, end = map(int, stage["years"].split("-"))
        years.extend(range(start, end + 1))
    assert years == list(range(1, 16))
    assert "13" in stages[-1]["years"]


def test_alert_is_not_a_crop_decision_and_reference_is_local_to_jawf():
    d = decide_for_location(location="مأرب", soil_ec_dsm=5)
    assert "actual_climate_data_ar" not in d
    assert "ECe" in d["salinity_alert_ar"]
    assert "زيتون" not in d["salinity_alert_ar"]
    assert d["evidence_role"] == "regional_screening"


def test_orchard_routes_never_insert_a_hectare():
    from api.routers.orchard import orchard_economics_endpoint, orchard_plan_endpoint

    for route in (orchard_plan_endpoint, orchard_economics_endpoint):
        assert route()["supported"] is False
        assert route(1.0)["is_recommendation"] is False


@pytest.mark.parametrize(
    ("governorate", "lat", "lon", "height", "expected"),
    [
        ("الحديدة", 14.8, 43.0, 1200, "western_highlands"),
        ("الحديدة", 14.8, 43.0, 900, None),
        ("الحديدة", 14.8, 43.0, 20, "tihama"),
        ("تعز", 13.6, 44.0, 900, None),
        ("تعز", 13.6, 44.0, 1400, "western_highlands"),
        ("حجة", 16.1, 43.0, 900, None),
        ("لحج", 13.1, 44.55, 1200, "western_highlands"),
        ("حضرموت", 15.94, 48.79, 700, "eastern_plateau"),
        ("حضرموت", 15.94, 48.79, 1600, None),
    ],
)
def test_gps_and_governorate_elevation_use_the_same_regional_screening(
    governorate, lat, lon, height, expected
):
    from api.agro_climate_zones import identify_zone_v2
    from api.geo_zone_locator import locate_and_recommend, locate_field

    named = identify_zone_v2(governorate, height)
    gps = locate_field(lat, lon, height)
    assert gps["governorate_ar"] == governorate
    assert gps["supported"] is named["supported"] is (expected is not None)
    if expected is not None:
        assert gps["zone"] == named["zone"] == expected
        assert gps["suited_crops_ar"] == named["suited_crops_ar"]
    else:
        assert (
            gps["multi_zone"] is True
            and gps["example_districts_ar"] == named["example_districts_ar"]
        )
        assert "zone" not in gps
        assert "recommendation_ar" not in locate_and_recommend(lat, lon, height)
        result = decide_for_location(lat=lat, lon=lon, elevation_m=height)
        assert not result["supported"] and "decision_summary_ar" not in result


def test_region_defers_card_contradictions_without_mutating_the_catalog():
    from api.decision_explainer import offline_explanation

    salty = decide_for_location(location="زبيد", soil_ec_dsm=6.4, soil_ec_method="saturated_paste")
    assert "المانجو" not in salty["suited_crops_ar"]
    assert (
        "المانجو" in salty["field_review_ar"]
        and "المانجو" not in salty["decision_summary_ar"].split("تحتاج فحص الحقل")[-1]
    )
    assert salty["field_review_ar"] in offline_explanation(salty)
    assert salty["decision"] == "HOLD"
    assert "المانجو" in decide_for_location(location="زبيد")["suited_crops_ar"]
    assert (
        "المانجو"
        in decide_for_location(location="زبيد", soil_ec_dsm=6.4, soil_ec_method="soil_water_1_5")[
            "suited_crops_ar"
        ]
    )
