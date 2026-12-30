"""اختبارات محاكاة الموسم (api.season_simulation) — منطق نقيّ بالكامل.

يغطّي: تطبيع المحصول (عربي/إنجليزي/غير مُعرّف)، GDD اليومي (قصّ الأساس/السقف)،
منحنى LAI، الكتلة الحيويّة عبر RUE، احتياج الماء FAO-56، الإنتاج = الكتلة × HI،
الإجهاد المائي، النطاق والثقة، والتدهور الرشيق عند نقص المدخلات.
لا حاجة لقاعدة أو شبكة.
"""

from dataclasses import asdict
from datetime import date

from api.season_simulation import (
    DayWeather,
    SimContext,
    crop_gdd_policy,
    fapar_from_ndvi,
    normalize_crop,
    simulate_season,
)


def _warm_days(n: int, t_min: float = 14.0, t_max: float = 30.0, et0: float = 5.0):
    """سلسلة طقس دافئة منتظمة لمحاكاة مستقرّة."""
    return [DayWeather(t_min_c=t_min, t_max_c=t_max, et0_mm=et0, rain_mm=0.0) for _ in range(n)]


def _gdd_series(crop: str | None, weather: list[DayWeather]) -> list[float]:
    """WS-C.1c Zero-Legacy: سلسلة GDD المحقونة كما يجلبها الراوتر من المحرّك (method=modified).

    المحاكاة لم تعد تحسب GDD محلّيّاً؛ الاختبارات تحقن السلسلة (نسخة اختبار لصيغة modified —
    الاختبارات مُستثناة من حارس الصيغ). الأساس/السقف من crop_gdd_policy (سياسة النموذج).
    """
    base, cap = crop_gdd_policy(crop)
    out = []
    for d in weather:
        tmax = max(min(d.t_max_c, cap), base)
        tmin = max(d.t_min_c, base)
        out.append(max(0.0, (tmax + tmin) / 2.0 - base))
    return out


# A recorded, ample seasonal irrigation total: tests whose subject is not the water balance
# pass it so the known-supply path is exercised (an irrigated season with no irrigation
# record withholds its yield — see TestUnknownIrrigation).
_ADEQUATE_IRRIGATION_MM = 1000.0


def _sim(crop, weather, **kw):
    """محاكاة موسم مع حقن سلسلة GDD المحرّك تلقائيّاً (ما لم تُمرَّر صراحةً) — نمط الراوتر."""
    kw.setdefault("gdd_daily_override", _gdd_series(crop, weather))
    return simulate_season(SimContext(crop=crop, weather=weather, **kw))


class TestNormalizeCrop:
    def test_known_english(self):
        key, known = normalize_crop("Wheat")
        assert key == "wheat"
        assert known is True

    def test_arabic_alias(self):
        key, known = normalize_crop("قمح")
        assert key == "wheat"
        assert known is True

    def test_unknown_crop_flagged(self):
        key, known = normalize_crop("dragonfruit")
        assert known is False

    def test_none_crop(self):
        key, known = normalize_crop(None)
        assert key == ""
        assert known is False


# WS-C.1c Zero-Legacy: نواة gdd_day أُزيلت من المنصّة (مِلك المحرّك، وتُختبَر هناك).
# المحاكاة تستهلك السلسلة المحقونة عبر ``_sim`` (نمط الراوتر).


class TestSimulateBasics:
    def test_empty_weather_has_no_fake_yield_or_water(self):
        r = simulate_season(SimContext(crop="wheat", weather=[]))
        assert r.days_simulated == 0
        assert r.yield_kg_ha is None
        assert r.yield_low_kg_ha is None
        assert r.yield_high_kg_ha is None
        assert r.water_need_mm is None
        assert r.gdd_total is None
        assert r.yield_status == "unavailable_no_weather"
        assert r.confidence == 0.0
        assert any("طقس" in w for w in r.warnings_ar)

    def test_gdd_accumulates(self):
        r = _sim("wheat", _warm_days(60))
        # 60 days * (mean 22 - base 0) = 1320
        assert r.gdd_total == 1320.0

    def test_positive_yield_and_biomass(self):
        r = _sim("wheat", _warm_days(120), irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        assert r.biomass_kg_ha > 0
        assert r.yield_kg_ha > 0
        # الإنتاج < الكتلة الحيويّة (HI < 1)
        assert r.yield_kg_ha < r.biomass_kg_ha

    def test_yield_range_brackets_central(self):
        r = _sim("wheat", _warm_days(120), irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        assert r.yield_low_kg_ha < r.yield_kg_ha < r.yield_high_kg_ha

    def test_water_need_positive(self):
        r = _sim("wheat", _warm_days(100))
        # 100 days * et0 5 * Kc(~0.4..1.15) ⇒ several hundred mm
        assert r.water_need_mm > 100

    def test_lai_within_crop_cap(self):
        r = _sim("wheat", _warm_days(120))
        assert 0 < r.lai_max <= 5.5  # سقف القمح


class TestMaturityAndConfidence:
    def test_maturity_reached_with_enough_gdd(self):
        # wheat gdd_to_maturity=2000 (crop card, crop-4); 100 warm days * 22 = 2200 ⇒ reached
        r = _sim("wheat", _warm_days(100))
        assert r.maturity_reached is True

    def test_immature_season_warns(self):
        r = _sim("wheat", _warm_days(20))
        assert r.maturity_reached is False
        assert any("النضج" in w for w in r.warnings_ar)

    def test_confidence_capped(self):
        r = _sim("wheat", _warm_days(120))
        assert r.confidence <= 0.85

    def test_unknown_crop_lower_confidence_and_warned(self):
        known = _sim("wheat", _warm_days(120), irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        unknown = _sim("dragonfruit", _warm_days(120), irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        assert unknown.crop_recognized is False
        assert unknown.confidence < known.confidence
        assert any("غير مُعرّف" in w for w in unknown.warnings_ar)


class TestWaterStress:
    def test_deficit_reduces_yield(self):
        weather = _warm_days(120)
        full = _sim("wheat", weather, irrigation_mm_total=1000.0)
        deficit = _sim("wheat", weather, irrigation_mm_total=10.0)
        assert deficit.water_stress_factor < full.water_stress_factor
        assert deficit.yield_kg_ha < full.yield_kg_ha
        assert any("عجز مائي" in w for w in deficit.warnings_ar)

    def test_unknown_irrigation_is_not_assumed_adequate(self):
        # Was ``test_no_supply_assumes_no_stress``: an unknown supply used to become
        # water_stress=1.0 with a prose-only assumption and an operational yield.
        r = _sim("wheat", _warm_days(120))
        assert r.water_stress_factor is None
        assert r.yield_kg_ha is None

    def test_deficit_does_not_invent_minimum_water(self):
        r = _sim("wheat", _warm_days(120), irrigation_mm_total=10.0)
        assert 0 < r.water_stress_factor < 0.4
        assert r.water_stress_factor == round(10.0 / r.water_need_mm, 3)


class TestEstimationAssumptions:
    def test_missing_et0_excluded_not_fabricated_and_noted(self):
        # WS-C.1b: طقس بلا ET₀ ولا سلسلة محقونة ⇒ لا Hargreaves محلّيّ داخل المنصّة.
        # الأيّام الناقصة تُستبعَد من احتياج الماء (لا تُلفَّق صفراً مُضلِّلاً) ويُوسَم القيد.
        weather = [DayWeather(t_min_c=14.0, t_max_c=30.0, et0_mm=None) for _ in range(60)]
        r = simulate_season(SimContext(crop="wheat", weather=weather))
        assert r.water_need_mm is None  # الغياب لا يساوي احتياج ماء صفريًا
        assert any("ET" in a for a in r.assumptions_ar)

    def test_injected_et0_series_yields_positive_water_need(self):
        # WS-C.1b: سلسلة ET0 كنسيّة محقونة من المحرّك ⇒ احتياج ماء موجب (المصدر الوحيد).
        weather = [DayWeather(t_min_c=14.0, t_max_c=30.0, et0_mm=None) for _ in range(60)]
        r = simulate_season(
            SimContext(crop="wheat", weather=weather, et0_daily_override=[5.0] * 60)
        )
        assert r.water_need_mm > 0

    def test_solar_estimated_when_absent(self):
        # solar=None دائماً في المسار الحالي ⇒ يُقدَّر ويُوسم
        r = _sim("wheat", _warm_days(60))
        assert any("الإشعاع" in a for a in r.assumptions_ar)

    def test_sowing_date_passthrough(self):
        r = simulate_season(
            SimContext(crop="wheat", sowing_date=date(2026, 1, 1), weather=_warm_days(90))
        )
        assert r.days_simulated == 90


class TestUnknownIrrigation:
    """An irrigated season with no irrigation record has an unknown supply — not zero,
    not adequate. The operational yield is withheld; the adequate-water what-if is a
    separate, declared scenario that is never the season's estimated yield."""

    def test_withholds_operational_yield_and_declares_it_machine_readably(self):
        r = _sim("wheat", _warm_days(120), irrigation_type="pivot")
        assert r.yield_status == "unavailable_unknown_irrigation"
        assert r.yield_kg_ha is None and r.yield_low_kg_ha is None and r.yield_high_kg_ha is None
        assert r.confidence == 0.0
        assert r.water_supply_mm is None
        assert r.water_stress_factor is None
        assert "IRRIGATION_SUPPLY_UNKNOWN" in r.limitations
        assert not any("افتُرض ريّ كافٍ" in a for a in r.assumptions_ar)

    def test_scenario_equals_the_adequate_supply_result_and_is_labelled(self):
        weather = _warm_days(120)
        unknown = _sim("wheat", weather, irrigation_type="pivot")
        adequate = _sim(
            "wheat", weather, irrigation_type="pivot", irrigation_mm_total=_ADEQUATE_IRRIGATION_MM
        )
        assert adequate.yield_status == "estimated" and adequate.water_stress_factor == 1.0
        assert unknown.scenario_basis == "adequate_irrigation_assumed"
        assert unknown.scenario_yield_kg_ha == adequate.yield_kg_ha
        assert adequate.scenario_yield_kg_ha is None and adequate.scenario_basis is None
        assert any("سيناريو" in a for a in unknown.assumptions_ar)
        assert "ليس تقديراً تشغيليّاً" in unknown.rationale_ar

    def test_unknown_supply_names_the_linked_record_not_an_unrecorded_irrigation(self):
        # The simulation reads irrigation from the linked season record only; the field's
        # operational water ledger does not feed it. The assumption must not tell an operator
        # who logged irrigation there to "record irrigation amounts".
        r = _sim("wheat", _warm_days(120), irrigation_type="pivot")
        text = " ".join(r.assumptions_ar)
        assert "سجلّ الموسم المرتبط بالمحاكاة" in text
        assert "لا يدخل المحاكاة بعد" in text
        assert "سجّل كمّيّات الريّ" not in text

    def test_some_rain_is_not_evidence_of_adequate_supplemental_irrigation(self):
        weather = _warm_days(120)
        for d in weather[:5]:
            d.rain_mm = 4.0
        r = _sim("wheat", weather, irrigation_type="drip")
        assert r.yield_status == "unavailable_unknown_irrigation"
        assert r.water_supply_mm is None  # rain alone is not this season's supply

    def test_undeclared_irrigation_type_is_treated_as_unknown_supply(self):
        r = _sim("wheat", _warm_days(120))
        assert r.yield_status == "unavailable_unknown_irrigation"

    def test_observed_zero_irrigation_is_a_known_supply_not_unknown(self):
        r = _sim("wheat", _warm_days(120), irrigation_type="pivot", irrigation_mm_total=0.0)
        assert r.yield_status == "unavailable_zero_water_supply"
        assert r.water_supply_mm == 0.0
        assert r.water_stress_factor == 0.0
        assert r.yield_kg_ha is None and r.confidence == 0.0
        assert "IRRIGATION_SUPPLY_UNKNOWN" not in r.limitations
        assert r.scenario_yield_kg_ha is None

    def test_invalid_irrigation_total_stays_invalid_without_a_scenario(self):
        r = _sim("wheat", _warm_days(120), irrigation_type="pivot", irrigation_mm_total=-5.0)
        assert r.yield_status == "unavailable_invalid_irrigation"
        assert r.scenario_yield_kg_ha is None

    def test_invalid_irrigation_total_with_rain_reports_no_rain_only_supply(self):
        weather = _warm_days(120)
        for d in weather[:10]:
            d.rain_mm = 12.0
        for bad in (float("nan"), -5.0):
            r = _sim("wheat", weather, irrigation_type="pivot", irrigation_mm_total=bad)
            assert r.yield_status == "unavailable_invalid_irrigation"
            assert "IRRIGATION_TOTAL_INVALID" in r.limitations
            assert r.water_supply_mm is None and r.water_stress_factor is None

    def test_unavailable_estimate_states_no_confidence_in_the_rationale(self):
        unknown = _sim("wheat", _warm_days(120), irrigation_type="pivot")
        assert "الثقة غير متاحة" in unknown.rationale_ar
        assert "الثقة 0%" not in unknown.rationale_ar and "الثقة 0٪" not in unknown.rationale_ar
        known = _sim("wheat", _warm_days(120), irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        assert f"الثقة {known.confidence:.0%}" in known.rationale_ar

    def test_rainfed_mature_season_with_rain_keeps_screening_estimate(self):
        weather = _warm_days(120)
        for day in weather:
            day.rain_mm = 3.0
        r = _sim("wheat", weather, irrigation_type="rainfed")
        assert r.yield_kg_ha > 0
        assert r.yield_status == "estimated_water_unverified"
        assert "IRRIGATION_SUPPLY_UNKNOWN" not in r.limitations
        assert r.scenario_yield_kg_ha is None

    def test_missing_weather_takes_precedence_and_publishes_no_scenario(self):
        weather = _warm_days(120)
        weather[3].rain_mm = None
        r = _sim("wheat", weather, irrigation_type="pivot")
        assert r.yield_status == "unavailable_missing_precipitation"
        assert r.scenario_yield_kg_ha is None


class TestResponseResultFields:
    """The route returns these SimResult fields verbatim via ``response_result_fields``."""

    def test_every_field_exists_on_the_result_and_the_response_model(self):
        from dataclasses import fields as dc_fields

        from api.season_models import SeasonSimResponse
        from api.season_simulation import RESPONSE_RESULT_FIELDS, SimResult

        result_fields = {f.name for f in dc_fields(SimResult)}
        assert set(RESPONSE_RESULT_FIELDS) <= result_fields
        assert set(RESPONSE_RESULT_FIELDS) <= set(SeasonSimResponse.model_fields)
        assert len(set(RESPONSE_RESULT_FIELDS)) == len(RESPONSE_RESULT_FIELDS)
        assert {"limitations", "warnings_ar"}.isdisjoint(RESPONSE_RESULT_FIELDS)

    def test_carries_the_scenario_and_status_unchanged(self):
        from api.season_simulation import response_result_fields

        r = _sim("wheat", _warm_days(120), irrigation_type="pivot")
        out = response_result_fields(r)
        assert out["yield_status"] == "unavailable_unknown_irrigation"
        assert out["scenario_yield_kg_ha"] == r.scenario_yield_kg_ha
        assert out["scenario_basis"] == "adequate_irrigation_assumed"
        assert out["confidence"] == r.confidence


class TestObservedFapar:
    """fAPAR مرصود (نموذج كفاءة الإنتاج RS) — حافظ للسلوك، بلا ثوابت مُختلقة."""

    def test_behavior_preserving_when_absent(self):
        # غياب observed_fapar ⇒ النتيجة مطابقة تماماً للسلوك الحالي.
        weather = _warm_days(120)
        baseline = simulate_season(SimContext(crop="wheat", weather=weather))
        explicit_none = simulate_season(
            SimContext(crop="wheat", weather=weather, observed_fapar=None)
        )
        assert asdict(baseline) == asdict(explicit_none)
        assert baseline.fapar_source == "modeled"

    def test_fapar_source_modeled_by_default(self):
        r = _sim("wheat", _warm_days(60))
        assert r.fapar_source == "modeled"

    def test_fapar_source_observed_when_supplied(self):
        r = simulate_season(SimContext(crop="wheat", weather=_warm_days(60), observed_fapar=0.7))
        assert r.fapar_source == "observed"
        assert any("مرصود" in a for a in r.assumptions_ar)

    def test_observed_scalar_drives_apar_exactly(self):
        # APAR == f × PAR_incident ⇒ biomass == RUE × Σ(PAR × f) × 10 (g/m²→kg/ha).
        # PAR = solar × 0.48؛ solar مُقدَّر ثابت لكلّ يوم (لا solar في الطقس).
        from api.season_simulation import _PAR_FRACTION, _params_for

        n = 50
        f = 0.6
        weather = _warm_days(n)
        r = _sim("wheat", weather, observed_fapar=f)
        p = _params_for("wheat")
        # solar مُقدَّر (لا تاريخ بذر) ⇒ المتوسّط السنويّ الاحتياطيّ 21.0 لكلّ يوم.
        solar = 21.0
        par = solar * _PAR_FRACTION
        expected_biomass_g_m2 = p.rue_g_per_mj * (par * f) * n
        expected_kg_ha = expected_biomass_g_m2 * 10.0
        assert r.biomass_kg_ha == round(expected_kg_ha, 1)

    def test_higher_observed_fapar_more_biomass(self):
        weather = _warm_days(120)
        low = _sim(
            "wheat", weather, observed_fapar=0.2, irrigation_mm_total=_ADEQUATE_IRRIGATION_MM
        )
        high = _sim(
            "wheat", weather, observed_fapar=0.9, irrigation_mm_total=_ADEQUATE_IRRIGATION_MM
        )
        assert high.biomass_kg_ha > low.biomass_kg_ha
        assert high.yield_kg_ha > low.yield_kg_ha

    def test_invalid_scalar_falls_back_to_modeled(self):
        weather = _warm_days(60)
        baseline = simulate_season(SimContext(crop="wheat", weather=weather))
        r = simulate_season(SimContext(crop="wheat", weather=weather, observed_fapar=1.5))
        assert r.fapar_source == "modeled"
        assert r.biomass_kg_ha == baseline.biomass_kg_ha
        assert any("غير صالح" in w for w in r.warnings_ar)

    def test_observed_series_per_day(self):
        n = 40
        series = [0.5] * n
        scalar = simulate_season(
            SimContext(crop="wheat", weather=_warm_days(n), observed_fapar=0.5)
        )
        per_day = simulate_season(
            SimContext(crop="wheat", weather=_warm_days(n), observed_fapar=series)
        )
        assert per_day.fapar_source == "observed"
        assert per_day.biomass_kg_ha == scalar.biomass_kg_ha

    def test_short_series_extends_with_last(self):
        # سلسلة أقصر من أيّام الموسم ⇒ تُمدَّد بآخر قيمة (لا انهيار).
        r = _sim("wheat", _warm_days(60), observed_fapar=[0.6, 0.7])
        assert r.fapar_source == "observed"
        assert r.biomass_kg_ha > 0


class TestFaparFromNdvi:
    """fAPAR ≈ 1.24·NDVI − 0.168 (Myneni & Williams, 1994) مقصوصة [0,1]."""

    def test_matches_cited_formula(self):
        # قيمة وسطيّة داخل النطاق المفتوح.
        ndvi = 0.5
        assert fapar_from_ndvi(ndvi) == 1.24 * ndvi - 0.168

    def test_another_sample(self):
        ndvi = 0.6
        assert fapar_from_ndvi(ndvi) == 1.24 * ndvi - 0.168

    def test_clamped_low(self):
        # NDVI صغير ⇒ القيمة سالبة نظريّاً ⇒ تُقصّ إلى 0.
        assert fapar_from_ndvi(0.1) == 0.0
        assert fapar_from_ndvi(-0.2) == 0.0

    def test_clamped_high(self):
        # NDVI كبير ⇒ القيمة > 1 ⇒ تُقصّ إلى 1.
        assert fapar_from_ndvi(0.99) == 1.0
        assert fapar_from_ndvi(1.0) == 1.0


class TestCropDifferences:
    def test_c4_maize_vs_wheat_biomass(self):
        # نفس الطقس: للذرة RUE أعلى لكن t_base أعلى أيضاً — نتأكّد فقط من نواتج موجبة مختلفة
        weather = _warm_days(120, t_min=18.0, t_max=32.0)
        maize = _sim("maize", weather, irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        wheat = _sim("wheat", weather, irrigation_mm_total=_ADEQUATE_IRRIGATION_MM)
        assert maize.biomass_kg_ha > 0
        assert wheat.biomass_kg_ha > 0
        # معاملاتهما تختلف ⇒ النتائج ليست متطابقة
        assert maize.yield_kg_ha != wheat.yield_kg_ha


class TestIncompleteWeatherTruth:
    def test_all_gdd_missing_is_unavailable_not_yield_zero(self):
        weather = _warm_days(120)
        out = simulate_season(
            SimContext(
                crop="wheat",
                weather=weather,
                gdd_daily_override=[None] * len(weather),
                et0_daily_override=[5.0] * len(weather),
            )
        )
        assert out.yield_kg_ha is None
        assert out.yield_low_kg_ha is None
        assert out.yield_high_kg_ha is None
        assert out.yield_status == "unavailable_missing_gdd"
        assert out.confidence == 0.0
        assert "GDD_SERIES_INCOMPLETE" in out.limitations

    def test_partial_gdd_missing_does_not_publish_complete_season_yield(self):
        weather = _warm_days(120)
        gdd = _gdd_series("wheat", weather)
        gdd[29] = None
        out = simulate_season(SimContext(crop="wheat", weather=weather, gdd_daily_override=gdd))
        assert out.yield_kg_ha is None
        assert out.yield_status == "unavailable_missing_gdd"

    def test_missing_et0_prevents_water_adjusted_yield_estimate(self):
        weather = _warm_days(120)
        weather[-1].et0_mm = None
        out = _sim(
            "wheat",
            weather,
            et0_daily_override=[5.0] * 119 + [None],
        )
        assert out.yield_kg_ha is None
        assert "ET0_SERIES_INCOMPLETE" in out.limitations

    def test_missing_rain_never_becomes_observed_zero(self):
        weather = _warm_days(120)
        weather[10].rain_mm = None
        out = _sim("wheat", weather, irrigation_mm_total=25.0)
        assert out.water_supply_mm is None
        assert "PRECIPITATION_SERIES_INCOMPLETE" in out.limitations
        # Unified with #1410: an unknown day of rain makes the water balance unprovable,
        # so no yield is published (fail closed), rather than a capped-confidence estimate.
        assert out.yield_kg_ha is None
        assert out.yield_status == "unavailable_missing_precipitation"
        assert out.confidence == 0.0

    def test_invalid_fapar_does_not_shift_later_day_measurements(self):
        weather = _warm_days(12)
        baseline = _sim("wheat", weather)
        invalid = _sim("wheat", weather, observed_fapar=[0.5, None, 0.8])
        assert invalid.fapar_source == "modeled"
        assert invalid.yield_kg_ha == baseline.yield_kg_ha
        assert any("fAPAR" in w for w in invalid.warnings_ar)

    def test_rainfed_zero_rain_does_not_assume_water_is_sufficient(self):
        weather = _warm_days(90)
        out = _sim("wheat", weather, irrigation_type="rainfed")
        assert out.water_supply_mm == 0.0
        assert out.water_stress_factor < 1.0
        assert out.yield_status == "unavailable_zero_water_supply"
        assert out.confidence == 0 and out.yield_kg_ha is None
        assert "RAINFED_INITIAL_SOIL_WATER_UNMODELED" in out.limitations
