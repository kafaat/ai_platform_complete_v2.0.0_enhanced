"""عقد معنى قيم ملاءمة/ملوحة المحاصيل (CROP-SUITABILITY-IMPLEMENTATIONS-DIVERGE-01).

ثلاثة أرقام لملوحة الذرة الرفيعة لا تقيس الشيء نفسه: soil-service ``ec_max = 8.0`` (حدّ درجة
صفريّة)، والمنصّة ``ec_max_dsm = 6.5`` (حدّ درجة صفريّة بتجميع مرجّح)، وبطاقة المحصول
``threshold_ece_ds_m = 6.8`` + ``slope 16`` (بداية تراجع الغلّة عند Maas–Hoffman). يفرض هذا الملفّ:

  • ECe للتربة وECw لماء الريّ لا يُخلطان (رفض بالنوع والكمّيّة).
  • أرقام كلّ مصدر محفوظة حرفيّاً في العقد، موسومة بمعناها ومصدرها وإصداره.
  • الدرجات التاريخيّة محفوظة في مقارنة منفصلة بشروط المناخ القديمة — لقطة التُقطت على الشيفرة
    **قبل** إعادة الهيكلة (``fixtures/crop_suitability_behaviour_snapshot.json``، 58c2cb22).
  • السياسة المرجعيّة تُعيد قيم Maas–Hoffman المحسوبة يدويّاً (ذرة رفيعة a=6.8 b=16 وغيرها).
  • أيّ خلاف **غير موثّق** بين المصادر (المعنى نفسه، رقم مختلف) يُسقِط؛ الموثّق بسببه يمرّ.
  • ``docs/farmland/SUITABILITY_POLICY_IMPACT.md`` مطابق لما يولّده سكربت الأثر.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from sahool_platform_path import ensure_platform_path

ensure_platform_path()

from shared.agronomy.crop_salinity import (  # noqa: E402
    DOCUMENTED_DIVERGENCES,
    DOCUMENTED_MEANING_COINCIDENCES,
    NOT_STATED,
    POLICY_SPECS,
    ConflictingSourceRecords,
    DocumentedCoincidence,
    DocumentedDivergence,
    KnockoutLimit,
    MeasurementMethod,
    Quantity,
    ResultType,
    SalinityQuantityMismatch,
    SalinityReading,
    SourceRef,
    SuitabilityPolicy,
    ValueMeaning,
    ValueRange,
    YieldDeclineCurve,
    ZeroScoreLimit,
    audit_divergences,
    audit_meaning_coincidences,
    compare_records,
    expected_relative_yield_maas_hoffman,
    find_divergences,
    find_meaning_coincidences,
    maas_hoffman_ece_at_relative_yield,
    policy_input_value,
)

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SNAPSHOT = _ROOT / "tests_v9" / "fixtures" / "crop_suitability_behaviour_snapshot.json"
_DOC = _ROOT / "docs" / "farmland" / "SUITABILITY_POLICY_IMPACT.md"


def _load_file(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


soil_science = _load_file(
    "soil_science_contract_under_test", _ROOT / "services" / "soil-service" / "soil_science.py"
)
impact = _load_file(
    "suitability_policy_impact_under_test",
    _ROOT / "scripts" / "farmland" / "suitability_policy_impact.py",
)

from api import crop_introduction, crop_suitability  # noqa: E402


@pytest.fixture(scope="module")
def records():
    return impact.all_contract_records()


def _curve(records, crop: str) -> YieldDeclineCurve:
    return next(r for r in records if isinstance(r, YieldDeclineCurve) and r.crop == crop)


_SRC = SourceRef("test:src", "tests_v9/x.py", "test reference", NOT_STATED, "declared: test")
_SRC_B = SourceRef("test:other", "tests_v9/y.py", "test reference", NOT_STATED, "declared: test")


# ─── ١. ECe و ECw لا يُخلطان ─────────────────────────────────────────────────


def test_irrigation_water_ecw_is_refused_by_the_soil_ece_reference_policy(records):
    curve = _curve(records, "sorghum")
    ecw = SalinityReading(4.0, Quantity.IRRIGATION_WATER_ECW, MeasurementMethod.WATER_SAMPLE_25C)
    with pytest.raises(SalinityQuantityMismatch):
        expected_relative_yield_maas_hoffman(ecw, curve)


@pytest.mark.parametrize(
    "policy",
    [
        SuitabilityPolicy.SUITABILITY_SCORE_LIMITING_FACTOR,
        SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED,
        SuitabilityPolicy.EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN,
    ],
)
def test_every_policy_refuses_ecw_and_other_soil_ec_quantities(policy):
    assert policy_input_value(policy, SalinityReading(3.0, Quantity.SOIL_ECE)) == 3.0
    for q in (
        Quantity.IRRIGATION_WATER_ECW,
        Quantity.SOIL_EC_DILUTION_EXTRACT,
        Quantity.BULK_SOIL_ECA,
    ):
        with pytest.raises(SalinityQuantityMismatch):
            policy_input_value(policy, SalinityReading(3.0, q))


def test_a_bare_number_cannot_enter_a_policy(records):
    with pytest.raises(TypeError):
        policy_input_value(SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED, 3.0)
    with pytest.raises(TypeError):
        expected_relative_yield_maas_hoffman(8.0, _curve(records, "sorghum"))


def test_a_curve_measured_as_ecw_cannot_score_a_soil_ece_reading():
    ecw_curve = YieldDeclineCurve(
        "sorghum",
        4.5,
        16.0,
        Quantity.IRRIGATION_WATER_ECW,
        MeasurementMethod.WATER_SAMPLE_25C,
        _SRC,
    )
    with pytest.raises(SalinityQuantityMismatch):
        expected_relative_yield_maas_hoffman(SalinityReading(5.0, Quantity.SOIL_ECE), ecw_curve)


def test_ece_and_ecw_records_are_never_compared_or_grouped_as_a_divergence():
    ece = ZeroScoreLimit("wheat", 6.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC)
    ecw = ZeroScoreLimit(
        "wheat", 4.0, Quantity.IRRIGATION_WATER_ECW, MeasurementMethod.WATER_SAMPLE_25C, _SRC_B
    )
    with pytest.raises(SalinityQuantityMismatch):
        compare_records(ece, ecw)
    assert find_divergences([ece, ecw]) == []


def test_different_meanings_are_not_comparable_even_with_equal_units():
    """6.8 «بداية تراجع الغلّة» ليس 6.8 «الدرجة تبلغ الصفر»."""
    curve = YieldDeclineCurve(
        "sorghum", 6.8, 16.0, Quantity.SOIL_ECE, MeasurementMethod.SATURATION_EXTRACT_25C, _SRC
    )
    limit = ZeroScoreLimit("sorghum", 6.8, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC_B)
    with pytest.raises(ValueError, match="different meanings"):
        compare_records(curve, limit)
    assert find_divergences([curve, limit]) == []


def test_salinity_records_refuse_a_non_salinity_quantity():
    with pytest.raises(SalinityQuantityMismatch):
        ZeroScoreLimit("wheat", 6.0, Quantity.SOIL_PH, MeasurementMethod.UNSPECIFIED, _SRC)
    with pytest.raises(SalinityQuantityMismatch):
        SalinityReading(6.5, Quantity.SOIL_PH)
    with pytest.raises(TypeError):
        SalinityReading(6.5, "soil_ece")


# ─── ٢. أرقام كلّ مصدر محفوظة حرفيّاً وموسومة بمعناها ────────────────────────

_SOIL_LIMITS = {"wheat": 6.0, "sorghum": 8.0, "tomato": 2.5, "date_palm": 12.0, "coffee": 2.0}
_PLATFORM_LIMITS = {
    "wheat": 6.0,
    "barley": 8.0,
    "sorghum": 6.5,
    "date_palm": 12.0,
    "tomato": 2.5,
    "potato": 1.7,
    "onion": 1.2,
    "alfalfa": 2.0,
}
_CARD_CURVES = {
    "sorghum": (6.8, 16.0),
    "wheat": (6.0, 7.1),
    "tomato": (2.5, 9.9),
    "date_palm": (4.0, 3.6),
    "barley": (8.0, 5.0),
    "potato": (1.7, 12.0),
    "onion": (1.2, 16.0),
    "alfalfa": (2.0, 7.3),
    "coffee": (1.5, 10.0),
}


def _by_source(records, source_id: str, kind):
    return {r.crop: r for r in records if r.source.source_id == source_id and isinstance(r, kind)}


def test_soil_service_numbers_are_loaded_unchanged_as_zero_score_limits(records):
    recs = _by_source(records, soil_science.SALINITY_SOURCE.source_id, ZeroScoreLimit)
    assert {c: r.limit_ds_m for c, r in recs.items()} == _SOIL_LIMITS
    for crop, p in soil_science.CROP_PROFILES.items():
        assert recs[crop].limit_ds_m == p["ec_max"]
        assert recs[crop].full_score_fraction == 0.5
        assert recs[crop].quantity is Quantity.SOIL_ECE
        assert "inferred" in recs[crop].source.quantity_basis
    ranges = [
        r
        for r in records
        if r.source.source_id == soil_science.SALINITY_SOURCE.source_id
        and isinstance(r, ValueRange)
    ]
    got = {(r.crop, r.meaning): r.values() for r in ranges}
    for crop, p in soil_science.CROP_PROFILES.items():
        assert got[(crop, ValueMeaning.OPTIMUM_RANGE)] == tuple(map(float, p["ph_opt"]))
        assert got[(crop, ValueMeaning.ACCEPTABLE_RANGE_ZERO_AT_BOUNDS)] == tuple(
            map(float, p["ph_ok"])
        )


def test_platform_numbers_are_loaded_unchanged_as_zero_score_limits(records):
    recs = _by_source(records, crop_suitability.SALINITY_SOURCE.source_id, ZeroScoreLimit)
    assert {c: r.limit_ds_m for c, r in recs.items()} == _PLATFORM_LIMITS
    for t in crop_suitability.CROP_TOLERANCES:
        assert recs[t.crop].limit_ds_m == t.ec_max_dsm
    intro = _by_source(records, crop_introduction.INTRO_SALINITY_SOURCE.source_id, ZeroScoreLimit)
    assert {c: r.limit_ds_m for c, r in intro.items()} == {
        c: t["ec_max"] for c, t in crop_introduction._INTRO_TOLERANCE.items()
    }


def test_crop_card_numbers_are_loaded_unchanged_as_yield_decline_curves(records):
    curves = {r.crop: r for r in records if isinstance(r, YieldDeclineCurve)}
    for crop, (a, b) in _CARD_CURVES.items():
        assert (curves[crop].threshold_ds_m, curves[crop].slope_pct_per_ds_m) == (a, b)
        assert curves[crop].quantity is Quantity.SOIL_ECE
        assert curves[crop].method is MeasurementMethod.SATURATION_EXTRACT_25C
    sorghum = curves["sorghum"]
    assert sorghum.source.artifact == "services/sahool-platform/core/crop_cards/sorghum.yaml"
    assert sorghum.source.reference == "FAO-56 Table 23; Maas & Hoffman 1977"
    assert sorghum.source.reference_version == "FAO-56 (Allen et al. 1998) Table 23"
    # مصدرٌ يقول صراحةً إنّه خارج الجدول لا يُنسَب إليه إصدار الجدول.
    assert curves["coffee"].source.reference_version == NOT_STATED
    assert "indicative" in curves["coffee"].note
    knockouts = {r.crop: r.max_value for r in records if isinstance(r, KnockoutLimit)}
    assert knockouts["sorghum"] == 12.0  # governing.ece_ds_m.max — معنى ثالث: إسقاط حاكم


def test_the_three_sorghum_numbers_keep_three_distinct_meanings(records):
    sorghum = {
        (r.source.source_id, r.meaning): r.values()
        for r in records
        if r.crop == "sorghum" and r.quantity is Quantity.SOIL_ECE
    }
    assert sorghum[(soil_science.SALINITY_SOURCE.source_id, ValueMeaning.ZERO_SCORE_LIMIT)] == (
        8.0,
        0.5,
    )
    assert sorghum[(crop_suitability.SALINITY_SOURCE.source_id, ValueMeaning.ZERO_SCORE_LIMIT)] == (
        6.5,
        0.5,
    )
    assert sorghum[("crop_card:sorghum", ValueMeaning.YIELD_DECLINE_CURVE)] == (6.8, 16.0)


def test_soil_service_no_longer_documents_ec_max_as_a_yield_decline_threshold(records):
    """الشيفرة لا تصف ``ec_max`` بـ«عتبة تدهور الغلّة» بجوار إعلانٍ يرفض هذا المعنى."""
    doc = soil_science._salinity_score.__doc__
    assert "حدّ الدرجة الصفريّة" in doc
    assert "عند العتبة (تدهور الغلّة)" not in doc
    soil = _by_source(records, soil_science.SALINITY_SOURCE.source_id, ZeroScoreLimit)
    assert all(r.note == "" for r in soil.values()), "stale note: the source comment was fixed"


# ─── ٣. السياسات المعلنة؛ لا تحويل تشغيليّ ──────────────────────────────────


def test_each_service_declares_its_current_policy_explicitly():
    assert soil_science.SUITABILITY_POLICY is SuitabilityPolicy.SUITABILITY_SCORE_LIMITING_FACTOR
    assert crop_suitability.SUITABILITY_POLICY is SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED
    assert (
        crop_introduction.INTRO_SUITABILITY_POLICY is SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED
    )
    for pol in (soil_science.SUITABILITY_POLICY, crop_suitability.SUITABILITY_POLICY):
        spec = POLICY_SPECS[pol]
        assert spec.operational
        assert spec.result_type is ResultType.SUITABILITY_SCORE_0_1
        assert spec.salinity_meaning is ValueMeaning.ZERO_SCORE_LIMIT


def test_the_reference_policy_is_documented_but_not_operational():
    spec = POLICY_SPECS[SuitabilityPolicy.EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN]
    assert spec.operational is False
    assert spec.result_type is ResultType.EXPECTED_RELATIVE_YIELD_PCT
    assert spec.salinity_meaning is ValueMeaning.YIELD_DECLINE_CURVE
    declared = {
        soil_science.SUITABILITY_POLICY,
        crop_suitability.SUITABILITY_POLICY,
        crop_introduction.INTRO_SUITABILITY_POLICY,
    }
    assert SuitabilityPolicy.EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN not in declared


# ─── ٤. مقارنة الدرجات التاريخيّة على لقطة قبل إعادة الهيكلة ─────────────


def _snapshot() -> dict:
    return json.loads(_SNAPSHOT.read_text(encoding="utf-8"))


def test_snapshot_covers_every_profile_of_both_services():
    snap = _snapshot()
    assert {c["in"][0] for c in snap["soil_service"]} == set(soil_science.CROP_PROFILES)
    assert {c["in"][0] for c in snap["platform"]} == {
        t.crop for t in crop_suitability.CROP_TOLERANCES
    }
    assert {c["in"][0] for c in snap["platform_crop_introduction"]} == set(
        crop_introduction._INTRO_TOLERANCE
    )


def _legacy_soil_projection(row):
    # A partial soil minimum used to be labelled as a complete score.
    score = row["score"] if row["score"] is not None else row["provisional_score"]
    return row["crop"], row["label_ar"], score, row["factors"]


def test_soil_service_preserves_all_legacy_factor_values_and_minima():
    for case in _snapshot()["soil_service"]:
        crop, ph, ec, tex = case["in"]
        got = soil_science.crop_suitability(crop=crop, ph=ph, ec=ec, texture_key=tex)
        old = case["out"]
        assert _legacy_soil_projection(got) == (crop, old["label_ar"], old["score"], old["factors"])
        if ph is None or ec is None:
            assert got["decision"] != "PROVISIONAL" and got["score"] is None
        else:
            if old["score"] == 0:
                assert got["decision"] == "HOLD"
            else:
                assert got["rating_ar"] == old["rating_ar"]
    for case in _snapshot()["soil_service_rank"]:
        ph, ec, tex = case["in"]
        got = soil_science.rank_crops(ph=ph, ec=ec, texture_key=tex)
        assert [_legacy_soil_projection(row) for row in got] == [
            (r["crop"], r["label_ar"], r["score"], r["factors"]) for r in case["out"]
        ]


def test_platform_preserves_legacy_numbers_only_with_explicit_climate_controls():
    # 20°C is inside every legacy profile's range. Compare all numbers without
    # importing the old assumption, labels or ranking into live requests.
    tols = {t.crop: t for t in crop_suitability.CROP_TOLERANCES}
    for case in _snapshot()["platform"]:
        crop, ph, ec, irr, rain, temp = case["in"]
        cond = crop_suitability.FieldConditions(ph, ec, rain, temp, irr)
        if temp is None:
            assert crop_suitability.score_crop(cond, tols[crop]).score is None
            cond = dataclasses.replace(cond, temp_mean_c=20)
        got = crop_suitability.score_crop(cond, tols[crop]).to_dict()
        assert got["score"] == case["out"]["score"], case["in"]
        assert got["reasons_ar"] and got["name_ar"] == case["out"]["name_ar"]
        if got["decision"] == "PROVISIONAL":
            assert got["rating_ar"] == case["out"]["rating_ar"]
    for case in _snapshot()["platform_rank"]:
        ph, ec, irr, rain, temp, crops = case["in"]
        cond = crop_suitability.FieldConditions(ph, ec, rain, 20 if temp is None else temp, irr)
        got = crop_suitability.rank_crops(cond, crops)["ranked"]
        assert {r["crop"]: r["score"] for r in got} == {
            r["crop"]: r["score"] for r in case["out"]["ranked"]
        }
        priority = {"PROVISIONAL": 0, "HOLD": 1, "REJECT": 2}
        keys = [(priority[r["decision"]], -r["score"]) for r in got]
        assert keys == sorted(keys)


def test_crop_introduction_preserves_legacy_numbers_only_with_explicit_climate_controls():
    for case in _snapshot()["platform_crop_introduction"]:
        crop, ph, ec = case["in"]
        assert not crop_introduction.check_field_fit(crop, ph, ec)["scored"]
        temp = sum(crop_introduction._INTRO_TOLERANCE[crop]["temp"]) / 2
        out = crop_introduction.check_field_fit(crop, ph, ec, temp_mean_c=temp, irrigated=True)
        if out["decision"] == "PROVISIONAL":
            assert out["rating_ar"] == case["out"]["rating_ar"]
        for key in ("crop", "score", "supported", "scored"):
            assert out[key] == case["out"][key], case["in"]


# ─── ٥. السياسة المرجعيّة تُعيد Maas–Hoffman المحسوبة يدويّاً ────────────────


@pytest.mark.parametrize(
    ("crop", "ece", "expected"),
    [
        # الذرة الرفيعة a=6.8 b=16: 100 حتى 6.8؛ 100−16×1.2=80.8؛ 100−16×3.2=48.8؛ صفر عند 13.05
        ("sorghum", 0.0, 100.0),
        ("sorghum", 6.8, 100.0),
        ("sorghum", 8.0, 80.8),
        ("sorghum", 10.0, 48.8),
        ("sorghum", 13.05, 0.0),
        ("sorghum", 20.0, 0.0),
        # القمح a=6.0 b=7.1: 100−7.1×4=71.6؛ 100−7.1×14=0.6
        ("wheat", 10.0, 71.6),
        ("wheat", 20.0, 0.6),
        # النخيل a=4.0 b=3.6: 100−3.6×8=71.2
        ("date_palm", 12.0, 71.2),
        # الطماطم a=2.5 b=9.9: 100−9.9×2.5=75.25
        ("tomato", 5.0, 75.25),
        # البصل a=1.2 b=16: 100−16×2=68
        ("onion", 3.2, 68.0),
    ],
)
def test_reference_policy_reproduces_hand_computed_maas_hoffman(records, crop, ece, expected):
    yr = expected_relative_yield_maas_hoffman(
        SalinityReading(ece, Quantity.SOIL_ECE, MeasurementMethod.SATURATION_EXTRACT_25C),
        _curve(records, crop),
    )
    assert yr == pytest.approx(expected, abs=1e-9)


def test_reference_policy_inverse_points_are_consistent(records):
    curve = _curve(records, "sorghum")
    assert maas_hoffman_ece_at_relative_yield(curve, 50.0) == pytest.approx(9.925)
    assert maas_hoffman_ece_at_relative_yield(curve, 0.0) == pytest.approx(13.05)


# ─── ٦. الخلافات: الموثّق يمرّ، غير الموثّق والبائت يُسقِطان ─────────────────


def test_repository_sources_have_no_undocumented_or_stale_divergence(records):
    audit = audit_divergences(records)
    assert audit.undocumented == (), [dataclasses.asdict(d) for d in audit.undocumented]
    assert audit.stale == ()
    assert {d.key for d in audit.documented} == set(DOCUMENTED_DIVERGENCES)
    assert ("sorghum", ValueMeaning.ZERO_SCORE_LIMIT) in {d.key for d in audit.documented}


def test_an_undocumented_divergence_fails_the_audit(records):
    rogue = ZeroScoreLimit("wheat", 5.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC)
    audit = audit_divergences([*records, rogue])
    assert not audit.ok
    assert [d.key for d in audit.undocumented] == [("wheat", ValueMeaning.ZERO_SCORE_LIMIT)]


def test_a_documented_divergence_with_a_reason_passes():
    a = ZeroScoreLimit("wheat", 5.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC)
    b = ZeroScoreLimit("wheat", 6.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC_B)
    key = ("wheat", ValueMeaning.ZERO_SCORE_LIMIT)
    pinned = {"test:src": (5.0, 0.5), "test:other": (6.0, 0.5)}
    assert audit_divergences([a, b], {key: DocumentedDivergence(pinned, "known: fixture")}).ok
    with pytest.raises(ValueError, match="no reason"):
        audit_divergences([a, b], {key: DocumentedDivergence(pinned, "  ")})


def test_a_documented_divergence_whose_numbers_changed_fails_again(records):
    """نسخ 6.8 (عتبة تراجع الغلّة) إلى حدّ soil-service الصفريّ لا يمرّ تحت توثيق 8.0 مقابل 6.5."""
    copied = [
        dataclasses.replace(r, limit_ds_m=6.8)
        if isinstance(r, ZeroScoreLimit)
        and r.crop == "sorghum"
        and r.source.source_id == soil_science.SALINITY_SOURCE.source_id
        else r
        for r in records
    ]
    audit = audit_divergences(copied)
    assert [d.key for d in audit.undocumented] == [("sorghum", ValueMeaning.ZERO_SCORE_LIMIT)]


def test_a_duplicated_crop_row_inside_one_source_is_refused_not_overwritten():
    """صفّ محصولٍ مكرّر بحدّ مختلف داخل ``CROP_TOLERANCES`` لا يُخفيه «الكتابة الأخيرة تفوز»."""
    sorghum = next(t for t in crop_suitability.CROP_TOLERANCES if t.crop == "sorghum")
    dup = dataclasses.replace(sorghum, ec_max_dsm=7.0)
    recs = crop_suitability.tolerance_contract_records([*crop_suitability.CROP_TOLERANCES, dup])
    with pytest.raises(ConflictingSourceRecords, match="sorghum/zero_score_limit"):
        find_divergences(recs)
    with pytest.raises(ConflictingSourceRecords):
        audit_divergences(recs)
    # تكرار بالقيم نفسها لا يُخفي خلافاً فيُقبَل.
    same = crop_suitability.tolerance_contract_records([*crop_suitability.CROP_TOLERANCES, sorghum])
    assert find_divergences(same) == []


def test_a_stale_documented_divergence_fails_the_audit():
    a = ZeroScoreLimit("wheat", 6.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC)
    b = ZeroScoreLimit("wheat", 6.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC_B)
    entry = DocumentedDivergence({"test:src": (5.0, 0.5), "test:other": (6.0, 0.5)}, "was 5 vs 6")
    audit = audit_divergences([a, b], {("wheat", ValueMeaning.ZERO_SCORE_LIMIT): entry})
    assert not audit.ok
    assert audit.stale == (("wheat", ValueMeaning.ZERO_SCORE_LIMIT),)


# ─── ٦ب. حدّ صفريّ يساوي عتبة بداية التراجع: خلط معنى مرجَّح يُبلَّغ عنه ─────────

_COINCIDING = {
    ("wheat", soil_science.SALINITY_SOURCE.source_id): 6.0,
    ("tomato", soil_science.SALINITY_SOURCE.source_id): 2.5,
    ("wheat", crop_suitability.SALINITY_SOURCE.source_id): 6.0,
    ("barley", crop_suitability.SALINITY_SOURCE.source_id): 8.0,
    ("tomato", crop_suitability.SALINITY_SOURCE.source_id): 2.5,
    ("potato", crop_suitability.SALINITY_SOURCE.source_id): 1.7,
    ("onion", crop_suitability.SALINITY_SOURCE.source_id): 1.2,
    ("alfalfa", crop_suitability.SALINITY_SOURCE.source_id): 2.0,
    ("cucumber", crop_introduction.INTRO_SALINITY_SOURCE.source_id): 2.5,
}


def test_repository_zero_score_limits_equal_to_the_decline_onset_are_all_reported(records):
    """التسعة التي نسخت عتبة FAO-56 (بداية التراجع) إلى حدّ صفريّ تُبلَّغ كلّها وموثّقة."""
    found = find_meaning_coincidences(records)
    assert {c.key: c.limit_ds_m for c in found} == _COINCIDING
    for c in found:
        assert c.limit_ds_m == c.threshold_ds_m
        assert c.curve_source == f"crop_card:{c.crop}"
        assert c.quantity is Quantity.SOIL_ECE
    audit = audit_meaning_coincidences(records)
    assert audit.ok, (audit.undocumented, audit.stale)
    assert set(DOCUMENTED_MEANING_COINCIDENCES) == set(_COINCIDING)
    # sorghum ليس منها: 8.0 و6.5 حدّان صفريّان مختلفان عن 6.8 — خلافٌ موثّق لا تطابق.
    assert "sorghum" not in {c.crop for c in found}


def test_copying_the_decline_onset_into_a_zero_score_limit_is_an_undocumented_coincidence(records):
    """نسخ 6.8 إلى حدّ المنصّة الصفريّ للذرة الرفيعة يظهر خلطَ معنى غير موثّق."""
    copied = [
        dataclasses.replace(r, limit_ds_m=6.8)
        if isinstance(r, ZeroScoreLimit)
        and r.crop == "sorghum"
        and r.source.source_id == crop_suitability.SALINITY_SOURCE.source_id
        else r
        for r in records
    ]
    audit = audit_meaning_coincidences(copied)
    assert not audit.ok
    assert [c.key for c in audit.undocumented] == [
        ("sorghum", crop_suitability.SALINITY_SOURCE.source_id)
    ]


def test_a_coincidence_needs_the_same_quantity_and_a_reasoned_live_entry():
    curve = YieldDeclineCurve(
        "wheat", 6.0, 7.1, Quantity.IRRIGATION_WATER_ECW, MeasurementMethod.WATER_SAMPLE_25C, _SRC
    )
    limit = ZeroScoreLimit("wheat", 6.0, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, _SRC_B)
    assert find_meaning_coincidences([curve, limit]) == []  # ECw ≠ ECe: ليس تطابقاً
    ece_curve = dataclasses.replace(curve, quantity=Quantity.SOIL_ECE)
    key = ("wheat", "test:other")
    assert audit_meaning_coincidences(
        [ece_curve, limit], {key: DocumentedCoincidence(6.0, "known: fixture")}
    ).ok
    with pytest.raises(ValueError, match="no reason"):
        audit_meaning_coincidences([ece_curve, limit], {key: DocumentedCoincidence(6.0, " ")})
    stale = audit_meaning_coincidences(
        [ece_curve, dataclasses.replace(limit, limit_ds_m=7.0)],
        {key: DocumentedCoincidence(6.0, "was equal")},
    )
    assert not stale.ok and stale.stale == (key,)


def test_impact_document_names_the_meaning_conflations():
    text = _DOC.read_text(encoding="utf-8")
    heading = "## Zero-score limits equal to the yield-decline onset: probable meaning conflation"
    assert heading in text
    section = text.split(heading, 1)[1].split("\n## ", 1)[0]
    for crop, _source in _COINCIDING:
        assert f"| {crop} |" in section


# ─── ٧. وثيقة الأثر مطابقة للمولِّد ──────────────────────────────────────────


def test_impact_document_matches_the_renderer():
    assert _DOC.read_text(encoding="utf-8") == impact.render(), (
        "docs/farmland/SUITABILITY_POLICY_IMPACT.md is stale: "
        "run python scripts/farmland/suitability_policy_impact.py"
    )


def test_impact_rows_show_the_sorghum_meaning_gap():
    rows = {(r.crop, r.ece): r for r in impact.comparison_rows()}
    assert len(rows) == 146
    at8 = rows[("sorghum", 8.0)]
    assert at8.cells["soil"].unsuitable and at8.cells["platform"].unsuitable
    assert at8.yr == pytest.approx(80.8)
    assert "soil≠ref" in at8.flips
    at68 = rows[("sorghum", 6.8)]
    assert at68.yr == 100.0 and at68.cells["platform"].unsuitable
    assert "current≠current" in at68.flips


@pytest.mark.parametrize("bad", [-1.0, False, float("inf"), float("nan")])
def test_bad_ece_cannot_earn_a_score_in_any_consumer(bad):
    from core.variety_suitability import salinity_suitability

    with pytest.raises(ValueError):
        soil_science.crop_suitability(crop="wheat", ph=6.5, ec=bad)
    with pytest.raises(ValueError):
        crop_suitability.rank_crops(crop_suitability.FieldConditions(6.5, bad), ["wheat"])
    assert not crop_introduction.check_field_fit("mango", 6.5, bad)["scored"]
    assert salinity_suitability("common_bean_yemen_1", bad)["class"] is None


def test_weighted_ranking_requires_actual_ph_and_ece():
    for ph, ec in ((None, 2.0), (7.0, None), (float("nan"), 2.0), (False, 2.0)):
        with pytest.raises(ValueError):
            crop_suitability.rank_crops(crop_suitability.FieldConditions(ph, ec), ["wheat"])
    # Partial observations remain valid only for the soil service's limiting-factor policy.
    assert soil_science.crop_suitability(crop="wheat", ph=6.5)["factors"] == {"ph": 1.0}
    assert soil_science.crop_suitability(crop="wheat")["score"] is None


def test_no_yield_curve_or_water_reading_can_enter_a_zero_score_policy(records):
    from shared.agronomy.suitability import salinity_score

    policy = crop_suitability.SUITABILITY_POLICY
    ece = SalinityReading(4.5, Quantity.SOIL_ECE)
    ecw = SalinityReading(4.5, Quantity.IRRIGATION_WATER_ECW)
    limit = _by_source(records, crop_suitability.SALINITY_SOURCE.source_id, ZeroScoreLimit)["wheat"]
    assert salinity_score(policy, ece, limit) == 0.5
    with pytest.raises(SalinityQuantityMismatch):
        salinity_score(policy, ecw, limit)
    with pytest.raises(SalinityQuantityMismatch):
        salinity_score(policy, ece, dataclasses.replace(limit, quantity=ecw.quantity))
    with pytest.raises(TypeError):
        salinity_score(policy, ece, _curve(records, "wheat"))
    with pytest.raises(ValueError):
        salinity_score(SuitabilityPolicy.EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN, ece, limit)


def test_same_soil_response_distinct_policy_and_unit():
    from core.engines.fuzzy import TrapezoidParams
    from core.engines.suitability import GoverningFactor, ModifyingFactor, evaluate_suitability

    soil = soil_science.crop_suitability(crop="wheat", ph=5.75, ec=4.5)
    assert soil["factors"] == {"ph": 0.5, "salinity": 0.5}
    assert soil["score"] == 0.5
    ranked = crop_suitability.rank_crops(
        crop_suitability.FieldConditions(5.75, 4.5, temp_mean_c=20, irrigated=True), ["wheat"]
    )
    assert ranked["ranked"][0]["score"] == 0.7
    # The offline evaluator uses the same pH shoulders, on its historical 0..100 scale.
    ph = ModifyingFactor("ph", "pH", 5.75, TrapezoidParams(5.5, 6, 7.5, 8.5), 2, 0.05, "lab")
    assert evaluate_suitability("wheat", [], [ph]).score == 50
    gate = GoverningFactor("ec", "ECe", 9, 0, 7, 0.02, "lab")
    failed = evaluate_suitability("wheat", [gate], [ph])
    assert failed.score == 0 and failed.failed_governing == ["ECe"]


def test_suitability_endpoints_share_the_ec_boundary_and_keep_field_permissions():
    from api.platform_runtime import get_current_user
    from api.routers import crop_cards, introduction
    from api.routers import crop_suitability as ranking
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    for module in (crop_cards, introduction, ranking):
        app.include_router(module.router)
    client = TestClient(app)
    url = "/api/v1/crop-cards/variety/common_bean_yemen_1/salinity-suitability"
    assert client.get(url, params={"ece": 2}).status_code == 401
    user = UserSchema(
        user_id="u",
        tenant_id="00000000-0000-0000-0000-000000000001",
        role=UserRole.MANAGER,
        name_ar="مدير",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    result = client.get(url, params={"ece": 2}).json()
    assert result["expected_yield_loss_pct"] is None
    assert result["parent_reference"]["expected_yield_loss_pct"] == 19
    assert client.get("/api/v1/introduction/candidates", params={"zone": "oops"}).status_code == 422
    assert (
        client.post(
            "/api/v1/crop-suitability", json={"ph": 7, "ec_dsm": 1, "crops": []}
        ).status_code
        == 422
    )
    assert client.get(url, params={"ece": 2, "ec_quantity": "soil_ece"}).status_code == 200
    invalid = [{"ec_quantity": "irrigation_water_ecw"}, {"ec_method": "soil_water_1_5"}]
    for extra in [*invalid, {"ece": -1}, {"ece": "NaN"}]:
        assert client.get(url, params={"ece": 2, **extra}).status_code == 422
    for route, crop in [
        ("/api/v1/crop-suitability", {"crops": ["wheat"]}),
        ("/api/v1/introduction/field-fit", {"crop": "mango"}),
    ]:
        body = {"ph": 6.5, "ec_dsm": 1.0, **crop}
        legacy = client.post(route, json=body)
        assert legacy.status_code == 200
        assert legacy.json()["decision"] == "HOLD"
        assert legacy.json() == client.post(route, json={**body, "ec_quantity": "soil_ece"}).json()
        for extra in [*invalid, {"ec_dsm": False}, {"ph": 16}, {"season_rain_mm": -2}]:
            assert client.post(route, json={**body, **extra}).status_code == 422


def test_mixed_or_invalid_factors_cannot_bypass_a_policy():
    from shared.agronomy.suitability import aggregate_score, weighted_mean

    for bad in (False, float("nan"), -0.5, 1.1):
        with pytest.raises(ValueError):
            aggregate_score(soil_science.SUITABILITY_POLICY, {"ph": 0.8, "texture": bad})
        with pytest.raises(ValueError):
            weighted_mean([(1.0, 0.2), (bad, 0.8)])
    with pytest.raises(ValueError):
        aggregate_score(crop_suitability.SUITABILITY_POLICY, {"ph": 1.0, "texture": 1.0})
    with pytest.raises(ValueError):
        aggregate_score(soil_science.SUITABILITY_POLICY, {"ph": 1.0, "rain": 1.0})
    assert weighted_mean([(0.25, 3.0), (1.0, 1.0)]) == 0.4375


def test_water_method_cannot_masquerade_as_soil_ece(records):
    from shared.agronomy.suitability import salinity_score

    wrong = SalinityReading(1.0, Quantity.SOIL_ECE, MeasurementMethod.WATER_SAMPLE_25C)
    limit = _by_source(records, soil_science.SALINITY_SOURCE.source_id, ZeroScoreLimit)["wheat"]
    with pytest.raises(SalinityQuantityMismatch):
        salinity_score(soil_science.SUITABILITY_POLICY, wrong, limit)
    with pytest.raises(SalinityQuantityMismatch):
        expected_relative_yield_maas_hoffman(wrong, _curve(records, "wheat"))


@pytest.mark.parametrize("method", ["ECw", "soil_water_1_5", None])
def test_unrecognised_methods_cannot_be_silently_compared_to_ece(records, method):
    from shared.agronomy.suitability import salinity_score

    reading = SalinityReading(1.0, Quantity.SOIL_ECE)
    limit = _by_source(records, soil_science.SALINITY_SOURCE.source_id, ZeroScoreLimit)["wheat"]
    curve = _curve(records, "wheat")
    wrong = dataclasses.replace(reading, method=method)
    with pytest.raises(SalinityQuantityMismatch):
        salinity_score(soil_science.SUITABILITY_POLICY, wrong, limit)
    with pytest.raises(SalinityQuantityMismatch):
        salinity_score(
            soil_science.SUITABILITY_POLICY, reading, dataclasses.replace(limit, method=method)
        )
    with pytest.raises(SalinityQuantityMismatch):
        expected_relative_yield_maas_hoffman(wrong, curve)
    with pytest.raises(SalinityQuantityMismatch):
        expected_relative_yield_maas_hoffman(reading, dataclasses.replace(curve, method=method))


@pytest.mark.parametrize(
    "change",
    [
        {"value": False},
        {"value": True},
        {"value": float("nan")},
        {"measurement_error": -0.5},
        {"measurement_error": float("inf")},
        {"min_acceptable": float("nan")},
    ],
)
def test_governing_factor_requires_real_measurements_before_classification(change):
    from core.engines.fuzzy import TrapezoidParams
    from core.engines.suitability import GoverningFactor, ModifyingFactor, evaluate_suitability

    gate = GoverningFactor("ec", "ECe", 2, 0, 7, 0.02, "lab")
    ph = ModifyingFactor("ph", "pH", 6, TrapezoidParams(5.5, 6, 7.5, 8.5), 1, 0.05, "lab")
    with pytest.raises(ValueError):
        evaluate_suitability("wheat", [dataclasses.replace(gate, **change)], [ph])
    if "measurement_error" in change:
        with pytest.raises(ValueError):
            evaluate_suitability("wheat", [gate], [dataclasses.replace(ph, **change)])


def test_partial_soil_projection_does_not_assert_good_salinity():
    result = soil_science.crop_suitability(crop="wheat", ph=6.5)
    assert result["decision"] == "HOLD" and result["rating_ar"] != "ممتاز"
    assert "ECe" in result["limiting_ar"] and "salinity" not in result["factors"]
    assert result["score"] is None and result["provisional_score"] == 1


def test_soil_limit_keeps_the_limiting_factor_and_explains_the_zero():
    row = soil_science.crop_suitability(crop="tomato", ph=6.4, ec=2.5)
    assert row["limiting_ar"] == "الملوحة (EC)"
    assert row["decision"] == "HOLD" and "صفر" in row["salinity_note_ar"]


@pytest.mark.parametrize("ece", [5.999, 6, 6.4])
def test_soil_component_never_acts_as_a_crop_knockout(ece):
    result = soil_science.crop_suitability(crop="wheat", ph=6.5, ec=ece)
    assert result["decision"] == "HOLD"
    assert bool(result["salinity_note_ar"]) is (ece >= 6)
