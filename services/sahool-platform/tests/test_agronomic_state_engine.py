"""اختبارات محرّك الحالة الزراعيّة الموحّدة — قاعدة الأرجحيّة الحاسمة.

فجوة تغطية (مراجعة الجولة ٣): قاعدة «الملوحة الحرجة تتجاوز NDVI الإيجابي»
(SAL-SOIL-03، ECe≥8) كانت بلا قفل انحدار. هنا نثبّتها + المسار الطبيعيّ (الحيويّة
الجيّدة تقود) + إعلان التعارض الصريح.
"""

from datetime import UTC, datetime, timedelta

import pytest
from core.agronomic_state_engine import (
    CanonicalFieldState,
    EconomicContext,
    SignalInput,
    assess_economics,
    compare_seasons,
    compose_field_state,
    state_to_event_row,
)


def test_critical_salinity_overrides_positive_ndvi():
    # NDVI عالٍ (حيويّة 0.85) لكن ملوحة تربة حرجة (EC=10 ≥ 8) ⇒ الملوحة تحكم.
    state = compose_field_state(
        "f1",
        [SignalInput(source="ndvi", value=0.85), SignalInput(source="soil_ec", value=10.0)],
        tenant_id="t1",
    )
    truths = state.operational_truths
    assert truths["salinity_class"] == "critical"
    assert truths["crop_vigor"] == 0.85  # الإشارة الإيجابيّة موجودة فعلاً
    # القرار الفعليّ: الملوحة الحرجة لا الحيويّة اللحظيّة.
    assert truths["effective_status"] == "salinity_limited"
    assert truths["effective_status_rule"] == "SAL-SOIL-03"
    # التعارض مُعلَن صراحةً (لا يُخفى أنّ مؤشّراً إيجابيّاً تجاوزته الملوحة).
    assert any(
        isinstance(c, dict) and c.get("resolution") == "salinity_critical_overrides"
        for c in state.contradictions
    )


def test_good_vigor_leads_when_no_dominant_constraint():
    state = compose_field_state("f2", [SignalInput(source="ndvi", value=0.8)], tenant_id="t1")
    assert state.operational_truths["effective_status"] == "vigor_led"
    assert state.contradictions == []  # لا تجاوز ⇒ لا تعارض


def test_moderate_salinity_does_not_override_positive_vigor():
    # ملوحة معتدلة (EC=5، دون 8) لا تُصنَّف critical ⇒ لا تتجاوز الحيويّة الجيّدة.
    state = compose_field_state(
        "f3",
        [SignalInput(source="ndvi", value=0.8), SignalInput(source="soil_ec", value=5.0)],
        tenant_id="t1",
    )
    assert state.operational_truths.get("salinity_class") != "critical"
    assert state.operational_truths["effective_status"] == "vigor_led"


# ── حدود عتبات الملوحة (SAL-SOIL-*): قفل انحدار `>=` لا `>` ──


def test_salinity_class_boundary_at_critical_threshold():
    # EC=8.0 بالضبط (≥ SALINITY_CRITICAL_ECE) ⇒ critical، لا moderate.
    # يقفل أنّ الشرط `ec >= 8.0` لا `ec > 8.0`.
    state = compose_field_state("f", [SignalInput(source="soil_ec", value=8.0)])
    assert state.operational_truths["salinity_class"] == "critical"
    # المخاطرة = min(8/16, 1) = 0.5 (حساب يدوي من الكود).
    assert state.operational_truths["salinity_risk"] == 0.5


def test_salinity_class_just_below_critical_is_moderate():
    # EC=7.99 (< 8) ⇒ moderate لا critical — جانب العتبة الآخر.
    state = compose_field_state("f", [SignalInput(source="soil_ec", value=7.99)])
    assert state.operational_truths["salinity_class"] == "moderate"


def test_salinity_class_boundary_at_moderate_threshold():
    # EC=4.0 بالضبط (≥ SALINITY_MODERATE_ECE) ⇒ moderate.
    # EC=3.99 (< 4) ⇒ low. يقفل حدّ `>= 4.0`.
    moderate = compose_field_state("f", [SignalInput(source="soil_ec", value=4.0)])
    assert moderate.operational_truths["salinity_class"] == "moderate"
    assert moderate.operational_truths["salinity_risk"] == 0.25  # 4/16
    low = compose_field_state("f", [SignalInput(source="soil_ec", value=3.99)])
    assert low.operational_truths["salinity_class"] == "low"


def test_salinity_risk_is_capped_at_one_for_extreme_ec():
    # EC=20 ⇒ المخاطرة = min(20/16, 1) = 1.0 (لا تتجاوز 1 رغم الـEC العالي).
    state = compose_field_state("f", [SignalInput(source="soil_ec", value=20.0)])
    assert state.operational_truths["salinity_risk"] == 1.0


# ── حدود عتبة الإجهاد الحراري (HEAT-01): heat >= 0.8 ──


def test_heat_severe_overrides_at_boundary():
    # heat=0.8 بالضبط (≥ 0.8) ⇒ heat_limited يتقدّم على الحيويّة الجيّدة.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.8), SignalInput(source="weather", value=0.8)],
    )
    assert state.operational_truths["effective_status"] == "heat_limited"
    assert state.operational_truths["effective_status_rule"] == "HEAT-01"


def test_heat_just_below_threshold_does_not_override():
    # heat=0.79 (< 0.8) ⇒ لا تجاوز، الحيويّة الجيّدة تقود.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.8), SignalInput(source="weather", value=0.79)],
    )
    assert state.operational_truths["effective_status"] == "vigor_led"


# ── حدود عتبة الحيويّة المنخفضة (RS-VIGOR-01): vigor < 0.4 ──


def test_low_vigor_boundary_strictly_below_point_four():
    # vigor=0.4 بالضبط ليس < 0.4 ⇒ vigor_led (لا vigor_stressed).
    led = compose_field_state("f", [SignalInput(source="ndvi", value=0.4)])
    assert led.operational_truths["crop_vigor"] == 0.4
    assert led.operational_truths["effective_status"] == "vigor_led"
    # vigor=0.39 (< 0.4) ⇒ vigor_stressed.
    stressed = compose_field_state("f", [SignalInput(source="ndvi", value=0.39)])
    assert stressed.operational_truths["crop_vigor"] == 0.39
    assert stressed.operational_truths["effective_status"] == "vigor_stressed"
    assert stressed.operational_truths["effective_status_rule"] == "RS-VIGOR-01"


# ── ترتيب الأسبقيّة بين القيود (arbitration ordering) ──


def test_salinity_critical_outranks_declining_trend():
    # ملوحة حرجة + اتّجاه هابط معاً ⇒ الملوحة (الأعلى أولويّةً) تحكم.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.7), SignalInput(source="soil_ec", value=10.0)],
        ndvi_trend_values=[0.7, 0.68, 0.66, 0.64, 0.62],
    )
    assert state.operational_truths["effective_status"] == "salinity_limited"


def test_heat_severe_outranks_declining_trend():
    # إجهاد حراري حادّ + اتّجاه هابط ⇒ الحرارة (أعلى أولويّةً من الاتّجاه) تحكم.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.7), SignalInput(source="weather", value=0.9)],
        ndvi_trend_values=[0.7, 0.68, 0.66, 0.64, 0.62],
    )
    assert state.operational_truths["effective_status"] == "heat_limited"


def test_declining_trend_warns_when_no_higher_constraint():
    # اتّجاه هابط أملس (CV منخفض) بلا ملوحة/حرارة ⇒ trend_warning (MON-TREND-01).
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.7)],
        ndvi_trend_values=[0.7, 0.68, 0.66, 0.64, 0.62],
    )
    assert state.operational_truths["ndvi_trend"] == "decreasing"
    assert state.operational_truths["effective_status"] == "trend_warning"
    assert state.operational_truths["effective_status_rule"] == "MON-TREND-01"


# ── إعلان التعارض مشروط بإيجابيّة المؤشّر (vigor > 0.5) ──


def test_override_not_logged_as_contradiction_when_vigor_not_positive():
    # ملوحة حرجة تتجاوز حيويّة 0.45 (ليست > 0.5) ⇒ لا تعارض مُسجّل (لا مؤشّر
    # إيجابي حقيقي ليُعلَن أنّه تجووز). الحالة الفعليّة تبقى salinity_limited.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.45), SignalInput(source="soil_ec", value=10.0)],
    )
    assert state.operational_truths["effective_status"] == "salinity_limited"
    assert state.contradictions == []


def test_heat_override_logs_explicit_contradiction():
    # حرارة حادّة تتجاوز حيويّة 0.7 (> 0.5) ⇒ تعارض مُعلَن بمعرّف heat_severe.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.7), SignalInput(source="weather", value=0.9)],
    )
    assert any(
        isinstance(c, dict)
        and c.get("type") == "positive_signal_overridden_by_heat_severe"
        and c.get("source_rule") == "HEAT-01"
        for c in state.contradictions
    )


# ── الصدق: غياب الإشارات يُعلَن لا يُختلق ──


def test_no_signals_declares_missing_and_no_fabricated_status():
    # بلا إشارات ⇒ لا حالة فعليّة مُختلقة، والثقة "none"، والنواقص مُعلَنة.
    state = compose_field_state("f", [])
    assert "effective_status" not in state.operational_truths
    assert state.confidence == "none"
    assert "spectral_indices (ndvi/ndre)" in state.missing_signals
    assert "soil_ec (الملوحة)" in state.missing_signals


def test_missing_soil_ec_is_declared_not_assumed_low():
    # حضور NDVI وحده دون soil_ec ⇒ لا salinity_class مُختلق، والنقص مُعلَن.
    state = compose_field_state("f", [SignalInput(source="ndvi", value=0.8)])
    assert "salinity_class" not in state.operational_truths
    assert "soil_ec (الملوحة)" in state.missing_signals


def test_insufficient_trend_samples_not_fabricated():
    # 3 قيم فقط (< 4) ⇒ لا يُحسَب ndvi_trend (لا اختراع اتّجاه من عيّنة قاصرة).
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.7)],
        ndvi_trend_values=[0.7, 0.6, 0.5],
    )
    assert "ndvi_trend" not in state.operational_truths


# ── الثقة (fuse_confidence): السقف الأدنى يحكم ──


def test_confidence_ceiling_ndvi_only_is_medium():
    # NDVI مصدر استقرائي سقفه medium ⇒ الثقة الكلّيّة medium لا high.
    state = compose_field_state("f", [SignalInput(source="ndvi", value=0.8)])
    assert state.confidence == "medium"


def test_confidence_lab_grade_soil_ec_is_high():
    # soil_ec يُترجَم لـ«ec» (مخبري) سقفه high ⇒ الثقة high.
    state = compose_field_state("f", [SignalInput(source="soil_ec", value=5.0)])
    assert state.confidence == "high"


def test_confidence_limited_by_weakest_source():
    # NDVI (medium) + soil_ec (high) ⇒ السقف الأدنى = medium يحكم.
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.8), SignalInput(source="soil_ec", value=5.0)],
    )
    assert state.confidence == "medium"


# ── مقاومة السحاب (cloud-aware fusion): تحويل الوزن للرادار ──


def test_heavy_cloud_shifts_dominance_to_sar():
    # غطاء سحب 50% ⇒ الرادار (sar) يصبح العائلة المهيمنة (البصري مُخفّض الوزن).
    state = compose_field_state(
        "f",
        [
            SignalInput(source="ndvi", value=0.7),
            SignalInput(source="rvi", value=0.6),
            SignalInput(source="cloud_cover", value=50.0),
        ],
    )
    assert state.operational_truths["crop_vigor_dominant"] == "sar"
    assert state.operational_truths["cloud_cover_pct"] == 50.0


def test_clear_sky_keeps_optical_dominant():
    # بلا سحب ⇒ البصري (optical) يبقى مهيمناً (وزن متساوٍ، أوّل أعلى).
    state = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.7), SignalInput(source="rvi", value=0.6)],
    )
    assert state.operational_truths["crop_vigor_dominant"] == "optical"


# ── assess_economics: قاعدة «العائد < التكلفة ⇒ لا تدخّل» ──


def test_economics_justified_when_gain_exceeds_cost():
    # عائد 150 > تكلفة 100 ⇒ مُبرَّر اقتصاديّاً، نسبة العائد/التكلفة 1.5.
    result = assess_economics(EconomicContext(intervention_cost=100.0, expected_gain=150.0))
    assert result["benefit_cost_ratio"] == 1.5
    assert result["economically_justified"] is True
    assert "economic_note_ar" not in result


def test_economics_not_justified_emits_no_intervention_note():
    # عائد 80 < تكلفة 100 ⇒ غير مُبرَّر، مع ملاحظة «لا تدخّل» الصريحة.
    result = assess_economics(EconomicContext(intervention_cost=100.0, expected_gain=80.0))
    assert result["benefit_cost_ratio"] == 0.8
    assert result["economically_justified"] is False
    assert "economic_note_ar" in result


def test_economics_zero_cost_avoids_division_and_is_not_justified():
    # تكلفة صفر ⇒ لا قسمة (نسبة None)، وغير مُبرَّر (الشرط cost > 0 يفشل).
    result = assess_economics(EconomicContext(intervention_cost=0.0, expected_gain=80.0))
    assert result["benefit_cost_ratio"] is None
    assert result["economically_justified"] is False


def test_economics_input_costs_total_and_per_hectare():
    # يجمع الأرقام فقط (يتجاهل القيم غير العدديّة) ويحسب التكلفة لكلّ هكتار.
    result = assess_economics(
        EconomicContext(input_costs={"seeds": 100, "labor": 50, "bad": "x"}, area_ha=2.0)
    )
    assert result["input_cost_total"] == 150
    assert result["cost_per_hectare"] == 75.0


# ── state_to_event_row: سيادة البيانات تتطلّب tenant_id (RLS) ──


def test_state_to_event_row_requires_tenant_id():
    # حالة بلا tenant_id ⇒ ValueError (لا حفظ بلا مالك/RLS).
    state = compose_field_state("f", [SignalInput(source="ndvi", value=0.8)])
    raised = False
    try:
        state_to_event_row(state)
    except ValueError:
        raised = True
    assert raised


def test_state_to_event_row_builds_canonical_event():
    # صفّ حدث مطابق للمخطّط: نوع الحدث، الكيان، المستأجر، المصدر «ai»، الحمولة dict.
    state = compose_field_state("f1", [SignalInput(source="ndvi", value=0.8)], tenant_id="t1")
    row = state_to_event_row(state, actor_id="a1", command_id="c1")
    assert row["event_type"] == "field.canonical_state_computed"
    assert row["entity_type"] == "field"
    assert row["entity_id"] == "f1"
    assert row["tenant_id"] == "t1"
    assert row["actor_id"] == "a1"
    assert row["source"] == "ai"
    assert isinstance(row["payload"], dict)


# ── explain_decision + to_dict/from_dict (replay/audit lineage) ──


def test_explain_decision_surfaces_winning_rule_and_conflicts():
    # سلسلة التفسير تُظهر الحالة الفعليّة، القاعدة الفائزة، والتعارض المحسوم.
    state = compose_field_state(
        "f1",
        [SignalInput(source="ndvi", value=0.85), SignalInput(source="soil_ec", value=10.0)],
        tenant_id="t1",
    )
    explanation = state.explain_decision()
    assert explanation["decision"]["effective_status"] == "salinity_limited"
    assert explanation["decision"]["winning_rule"] == "SAL-SOIL-03"
    assert len(explanation["conflicts_resolved"]) == 1


def test_to_dict_from_dict_roundtrip_preserves_state():
    # التسلسل ثمّ إعادة البناء يحفظ الحقول الجوهريّة (للمقارنة الموسميّة/replay).
    state = compose_field_state(
        "f9",
        [SignalInput(source="ndvi", value=0.85), SignalInput(source="soil_ec", value=10.0)],
        tenant_id="t1",
    )
    rebuilt = CanonicalFieldState.from_dict(state.to_dict())
    assert rebuilt.field_id == "f9"
    assert rebuilt.tenant_id == "t1"
    assert rebuilt.operational_truths["effective_status"] == "salinity_limited"


# ── compare_seasons: مقارنة المتاح فقط + تنبيهات التدهور ──


def test_compare_seasons_flags_rising_salinity_and_vigor_drop():
    # حيويّة هابطة (-25%) وملوحة صاعدة ⇒ تنبيهان صريحان + دلتا محسوبة.
    current = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.6), SignalInput(source="soil_ec", value=12.0)],
        tenant_id="t1",
    )
    previous = compose_field_state(
        "f",
        [SignalInput(source="ndvi", value=0.8), SignalInput(source="soil_ec", value=2.0)],
        tenant_id="t1",
    )
    result = compare_seasons(current, previous)
    assert result["deltas"]["crop_vigor"]["delta"] == -0.2
    assert result["deltas"]["crop_vigor"]["pct_change"] == -25.0
    assert result["deltas"]["salinity_risk"]["delta"] == 0.63
    # تنبيها الملوحة الصاعدة والحيويّة الهابطة موجودان.
    assert any("الملوحة ترتفع" in n for n in result["notes_ar"])
    assert any("الحيويّة أدنى" in n for n in result["notes_ar"])


def test_compare_seasons_declares_metric_missing_in_one_season():
    # مقياس (kc) غائب في كلا الموسمين ⇒ يُعلَن «غير متاح» لا يُختلق دلتا له.
    current = compose_field_state("f", [SignalInput(source="ndvi", value=0.6)], tenant_id="t1")
    previous = compose_field_state("f", [SignalInput(source="ndvi", value=0.7)], tenant_id="t1")
    result = compare_seasons(current, previous)
    assert "kc" not in result["deltas"]
    assert any("kc" in n and "غير متاح" in n for n in result["notes_ar"])


# ── register case 1: cloud / coverage are evidence, not defaults ──
# Cloud cover was defaulted to 0 % when absent (recorded as cloud_cover_pct 0.0) and the
# field coverage of a remote-sensing value was never consulted.


def test_unknown_cloud_is_recorded_unknown_not_zero():
    state = compose_field_state("f", [SignalInput(source="ndvi", value=0.7)])
    truths = state.operational_truths
    assert truths["cloud_cover_pct"] is None
    assert any("cloud cover unknown" in n for n in truths["crop_vigor_notes"])


def test_low_field_coverage_value_is_not_fused():
    state = compose_field_state(
        "f",
        [
            SignalInput(source="ndvi", value=0.78, field_coverage=0.05),
            SignalInput(source="cloud_cover", value=95.0),
        ],
    )
    assert "crop_vigor" not in state.operational_truths
    assert any(m.startswith("ndvi (field_coverage 0.05") for m in state.missing_signals)


def test_covered_value_is_still_fused():
    state = compose_field_state(
        "f",
        [
            SignalInput(source="ndvi", value=0.7, field_coverage=0.95),
            SignalInput(source="cloud_cover", value=5.0),
        ],
    )
    assert state.operational_truths["crop_vigor"] == 0.7
    assert state.operational_truths["cloud_cover_pct"] == 5.0


# ── One coverage rule for every value of an image, not for the fused vigour alone ──
# The leaf area read the refused NDVI, and the bare-soil and salinity indications were never asked.


def _image(coverage, **more):
    return [
        SignalInput(source=source, value=value, field_coverage=coverage, **more)
        for source, value in (("ndvi", 0.78), ("bsi", 0.15), ("si", 0.3))
    ]


_IMAGE_TRUTHS = ("crop_vigor", "lai", "bare_soil_index", "spectral_salinity")


@pytest.mark.parametrize(
    "coverage", [0.0, 0.05, 0.59, -0.01, float("nan"), True, False, 1.01, float("inf"), "bad", {}]
)
def test_a_refused_image_feeds_no_truth_at_all(coverage):
    state = compose_field_state("f", [*_image(coverage), SignalInput(source="soil_ec", value=2.0)])
    assert not [k for k in state.operational_truths if k.startswith(_IMAGE_TRUTHS)]
    assert [p["source"] for p in state.provenance] == ["soil_ec"]
    for source in ("ndvi", "bsi", "si"):  # each refused value is named, once
        named = [m for m in state.missing_signals if m.startswith(f"{source} (field_coverage")]
        assert len(named) == 1
        judged = type(coverage) is float and 0 <= coverage <= 1
        assert ("invalid" in named[0]) is not judged  # a share that is no share is not a low one
    assert state.operational_truths["salinity_class"] == "low"  # the soil sample stands


@pytest.mark.parametrize("coverage", [0.60, 1.0, 1, None])  # None: not measured, declared elsewhere
def test_an_accepted_image_feeds_all_its_truths(coverage):
    state = compose_field_state("f", _image(coverage))
    truths = state.operational_truths
    assert set(_IMAGE_TRUTHS) <= set(truths)
    assert truths["lai"] == 3.33
    assert not any("field_coverage" in m for m in state.missing_signals)


def test_an_image_that_is_not_current_feeds_no_truth_at_all():
    state = compose_field_state("f", _image(0.95, current=False))
    assert not [k for k in state.operational_truths if k.startswith(_IMAGE_TRUTHS)]
    assert [m for m in state.missing_signals if m.endswith("(not current)")] == [
        "ndvi (not current)",
        "bsi (not current)",
        "si (not current)",
    ]


@pytest.mark.parametrize("newer", [{"field_coverage": 0.05}, {"current": False}, {"value": None}])
def test_a_newer_refused_value_does_not_hide_the_accepted_one(newer):
    accepted = _image(0.95)
    alone = compose_field_state("f", accepted).operational_truths
    refused = [
        SignalInput(**{"source": s.source, "value": s.value / 2, "field_coverage": 0.95, **newer})
        for s in accepted
    ]
    truths = compose_field_state("f", accepted + refused).operational_truths
    assert {k: truths[k] for k in _IMAGE_TRUTHS} == {k: alone[k] for k in _IMAGE_TRUTHS}


def _index(a, b):
    return (a - b) / (a + b)


def _vigour(**values):
    signals = [SignalInput(source=k, value=v) for k, v in values.items()]
    return compose_field_state("f", signals).operational_truths


# Surface reflectance of green, red, red edge, near infrared and the two short-wave bands.
@pytest.mark.parametrize(
    "bands,status",
    [
        ((0.06, 0.035, 0.10, 0.48, 0.18, 0.085), "vigor_led"),  # a dense crop
        ((0.08, 0.07, 0.13, 0.35, 0.22, 0.13), "vigor_led"),
        ((0.11, 0.13, 0.17, 0.26, 0.29, 0.22), "vigor_stressed"),  # a sparse one
    ],
)
def test_the_water_and_salt_indices_leave_the_vigour_as_it_is(bands, status):
    """The live answer carries all four: a dense crop was called stressed (0.86 became 0.27)."""
    green, red, edge, nir, swir1, swir2 = bands
    canopy = {"ndvi": _index(nir, red), "ndre": _index(nir, edge)}
    alone = _vigour(**canopy)
    others = {"ndsi": _index(swir1, swir2), "ndwi": _index(green, nir)}
    truths = _vigour(**canopy, **others)
    assert truths["effective_status"] == status
    for key in ("crop_vigor", "crop_vigor_confidence", "effective_status", "lai"):
        assert truths[key] == alone[key]
    # Still told, each under its own name.
    assert truths["swir_salinity_index"] == round(others["ndsi"], 3)
    assert truths["water_index"] == round(others["ndwi"], 3)
    assert truths["swir_salinity_index_class"] == truths["water_index_class"] == "indication"


def test_more_salt_in_the_image_never_raises_the_vigour_or_ends_its_check():
    seen = [_vigour(ndvi=0.35, ndsi=salt) for salt in (0.05, 0.45, 0.50, 0.95)]
    assert {t["crop_vigor"] for t in seen} == {0.35}
    assert {t["effective_status"] for t in seen} == {"vigor_stressed"}


@pytest.mark.parametrize("source", ["ndsi", "ndwi"])
def test_a_field_seen_by_no_canopy_index_has_no_vigour(source):
    state = compose_field_state("f", [SignalInput(source=source, value=0.5)])
    assert "crop_vigor" not in state.operational_truths
    assert "effective_status" not in state.operational_truths
    assert "spectral_indices (ndvi/ndre)" in state.missing_signals


@pytest.mark.parametrize("source", ["bsi", "si", "ndsi", "ndwi"])
def test_an_old_indication_is_told_but_takes_no_confidence(source):
    """One old water image lowered the field's confidence, and with it the critical-salt alert."""
    old, new = ((datetime.now(UTC) - timedelta(days=days)).isoformat() for days in (20, 1))
    rest = [
        SignalInput(source="ndvi", value=0.7, observed_at=new),
        SignalInput(source="soil_ec", value=9.0, observed_at=new),
    ]
    aged = SignalInput(source=source, value=0.1, observed_at=old)
    state, without = compose_field_state("f", [*rest, aged]), compose_field_state("f", rest)
    assert state.confidence == without.confidence != "low"
    (told,) = [c for c in state.contradictions if c.get("type") == "stale_observation"]
    assert told["sources"] == [source] and "مخفّضة" not in told["reason_ar"]
    # What governs still counts, and an indication alone has nothing else to rest on.
    rest[0] = SignalInput(source="ndvi", value=0.7, observed_at=old)
    assert compose_field_state("f", [*rest, aged]).confidence == "low"
    fresh = SignalInput(source=source, value=0.1, observed_at=new)
    assert (
        compose_field_state("f", [aged]).confidence != compose_field_state("f", [fresh]).confidence
    )


@pytest.mark.parametrize(
    "beside",
    [
        SignalInput(source="ndvi", value=0.7, current=False),  # received, not accepted
        SignalInput(source="cloud_cover", value=0.1),  # says how, not what
    ],
    ids=lambda signal: signal.source,
)
def test_an_old_indication_with_nothing_governing_beside_it_takes_confidence(beside):
    """Counted as governing, either would leave a month-old hint as sure as today's."""
    old, new = ((datetime.now(UTC) - timedelta(days=days)).isoformat() for days in (20, 1))
    aged, fresh = (
        compose_field_state("f", [beside, SignalInput(source="ndre", value=None), hint])
        for hint in (SignalInput(source="si", value=0.1, observed_at=when) for when in (old, new))
    )
    levels = ["none", "low", "medium", "high"]
    assert levels.index(aged.confidence) == levels.index(fresh.confidence) - 1
    (told,) = [c for c in aged.contradictions if c.get("type") == "stale_observation"]
    assert told["sources"] == ["si"] and "مخفّضة" in told["reason_ar"]


@pytest.mark.parametrize("source", ["ndre", "rvi"])
def test_an_old_canopy_or_radar_reading_still_takes_confidence(source):
    old, new = ((datetime.now(UTC) - timedelta(days=days)).isoformat() for days in (20, 1))
    ndvi = SignalInput(source="ndvi", value=0.7, observed_at=new)
    beside = [SignalInput(source=source, value=0.5, observed_at=when) for when in (old, new)]
    aged, fresh = (compose_field_state("f", [ndvi, s]).confidence for s in beside)
    levels = ["none", "low", "medium", "high"]
    assert levels.index(aged) == levels.index(fresh) - 1


def test_the_record_says_the_water_and_salt_images_gave_no_vigour():
    signals = [SignalInput(source=s, value=0.3) for s in ("ndvi", "ndre", "ndsi", "ndwi")]
    gave = {
        p["source"]
        for p in compose_field_state("f", signals).provenance
        if p.get("contributes_to") == "crop_vigor"
    }
    assert gave == {"ndvi", "ndre"}


def test_the_fusion_version_changed_with_the_meaning_of_the_vigour():
    assert compose_field_state("f", []).to_dict()["fusion_strategy_version"] == "1.1"
    stored = compose_field_state("f", []).to_dict()
    del stored["fusion_strategy_version"]
    assert CanonicalFieldState.from_dict(stored).fusion_strategy_version == "1.0"


def test_of_two_accepted_values_the_last_one_speaks():
    newer = [SignalInput(source=s.source, value=s.value / 2) for s in _image(0.95)]
    truths = compose_field_state("f", _image(0.95) + newer).operational_truths
    alone = compose_field_state("f", newer).operational_truths
    for key in ("lai", "bare_soil_index", "spectral_salinity"):
        assert truths[key] == alone[key]


@pytest.mark.parametrize("source", ["ndvi", "ndre", "ndsi", "ndwi", "bsi", "si", "rvi", "sar"])
def test_every_value_of_an_image_is_held_to_the_same_share_of_the_field(source):
    refused = SignalInput(source=source, value=0.5, field_coverage=0.05)
    state = compose_field_state("f", [refused])
    assert state.operational_truths == {}
    assert any(m.startswith(f"{source} (field_coverage 0.05") for m in state.missing_signals)
    # A refused image is worth no more than none, and it does not make the rest surer.
    assert state.confidence == compose_field_state("f", []).confidence == "none"
    cloud = SignalInput(source="cloud_cover", value=10.0)
    assert compose_field_state("f", [refused, cloud]).confidence == "none"
    lab = SignalInput(source="soil_ec", value=2.0)
    assert compose_field_state("f", [lab]).confidence == "high"
    assert compose_field_state("f", [lab, refused]).confidence != "high"


def test_the_share_of_the_field_judges_images_only():
    others = [
        SignalInput(source=source, value=value, field_coverage=0.05)
        for source, value in (("soil_ec", 10.0), ("weather", 0.3), ("cloud_cover", 95.0))
    ]
    state = compose_field_state("f", [SignalInput(source="rvi", value=0.5), *others])
    truths = state.operational_truths
    assert truths["salinity_class"] == "critical"
    assert (truths["heat_risk"], truths["cloud_cover_pct"]) == (0.3, 95.0)
    assert not any("field_coverage" in m for m in state.missing_signals)


def test_seasons_are_not_compared_on_the_leaf_area_of_a_refused_image():
    previous = compose_field_state("f", _image(0.95))
    current = compose_field_state("f", _image(0.05))
    result = compare_seasons(current, previous)
    assert result["deltas"] == {}
    assert any(n.startswith("lai:") and "غير متاح" in n for n in result["notes_ar"])
    kept = compare_seasons(compose_field_state("f", _image(0.60)), previous)
    assert kept["deltas"]["lai"]["delta"] == 0


def test_the_whole_path_from_the_sensing_answer_applies_the_rule():
    from core.field_intelligence_coordinator import FieldRequest, run_field_intelligence

    def run(coverage):
        answer = {"ndvi": 0.78, "bsi": 0.15, "si": 0.3, "field_coverage": coverage}
        request = FieldRequest(field_id="f", tenant_id="t")
        result = run_field_intelligence(request, sensing_fn=lambda _req: dict(answer))
        return set(result.canonical_state.operational_truths)

    assert set(_IMAGE_TRUTHS) <= run(0.60)
    assert not run(0.59) & set(_IMAGE_TRUTHS)


def test_an_index_without_a_direction_has_no_severe_patches():
    """NDWI falls over a dense crop: neither its low nor its high patch is «شديد»."""
    from core.spatial.indicators import GeoBBox, SpatialIndex, detect_zones_of_interest

    box = GeoBBox(44.0, 15.0, 44.01, 15.01)
    patch = [[0.2 if r < 2 and c < 3 else 0.7 for c in range(8)] for r in range(8)]
    turned = [[-v for v in row] for row in patch]
    for index in (SpatialIndex.NDWI, SpatialIndex.BSI):
        assert detect_zones_of_interest(patch, index, box) == []
        assert detect_zones_of_interest(turned, index, box) == []
    assert detect_zones_of_interest(patch, SpatialIndex.NDVI, box)
    for high_is_bad in (SpatialIndex.CWSI, SpatialIndex.SI):
        assert detect_zones_of_interest(turned, high_is_bad, box)
        assert not detect_zones_of_interest(patch, high_is_bad, box)
