from datetime import date

import pytest
from api.inventory_models import InventoryLabEvidence, validate_inventory_lab_evidence
from core.lab_sampling import (
    GeoSamplePoint,
    SoilLabResult,
    analyze_soil_lab_result,
    classify_soil_ec,
    classify_soil_ph,
    lab_decision_context,
)
from pydantic import ValidationError


def test_geo_sample_point_validates_coordinates_and_soil_depth():
    ok = GeoSamplePoint(
        sample_id="s1",
        field_id="f1",
        kind="soil",
        latitude=15.1,
        longitude=44.2,
        depth_cm_from=0,
        depth_cm_to=30,
        sampled_on=date(2026, 6, 25),
        gps_accuracy_m=3.0,
    )
    assert ok.validate() == []
    bad = GeoSamplePoint(sample_id="", field_id="", kind="soil", latitude=99, longitude=200)
    assert set(bad.validate()) >= {
        "sample_id is required",
        "field_id is required",
        "latitude out of range",
        "longitude out of range",
        "soil sample depth range is required",
    }


def test_soil_lab_classification_flags_without_fabrication():
    out = analyze_soil_lab_result(
        SoilLabResult(sample_id="s1", ph=8.8, ec_dsm=6.2, organic_matter_pct=0.7, approved=True)
    )
    assert "pH خارج النطاق الملائم" in out["hazard_flags_ar"]
    assert "ملوحة تربة مرتفعة" in out["hazard_flags_ar"]
    assert "مادة عضوية منخفضة" in out["hazard_flags_ar"]
    assert set(out["missing_inputs"]) >= {"nitrogen_mg_kg", "phosphorus_mg_kg", "potassium_mg_kg"}
    assert out["decision_usable"] is False


def test_soil_lab_ready_only_when_approved_and_complete():
    result = SoilLabResult(
        sample_id="s2",
        ph=7.4,
        ec_dsm=1.2,
        organic_matter_pct=2.5,
        nitrogen_mg_kg=30,
        phosphorus_mg_kg=18,
        potassium_mg_kg=220,
        approved=True,
    )
    out = analyze_soil_lab_result(result)
    assert out["decision_usable"] is True
    ctx = lab_decision_context(soil=out, water=None)
    assert ctx["soil_lab_ready_for_fertilizer"] is True
    assert ctx["recommendation_gate"] == "allow"


def test_unapproved_soil_blocks_decision_gate():
    result = SoilLabResult(
        sample_id="s3",
        ph=7.4,
        ec_dsm=1.2,
        organic_matter_pct=2.5,
        nitrogen_mg_kg=30,
        phosphorus_mg_kg=18,
        potassium_mg_kg=220,
        approved=False,
    )
    out = analyze_soil_lab_result(result)
    ctx = lab_decision_context(soil=out, water=None)
    assert "نتيجة التربة غير معتمدة" in ctx["blockers_ar"]
    assert ctx["recommendation_gate"] == "needs_review"


def test_soil_threshold_edges():
    assert classify_soil_ph(7.8)["class"] == "acceptable"
    assert classify_soil_ph(8.6)["class"] == "strong_alkaline"
    assert classify_soil_ec(4.0)["class"] == "high"
    assert classify_soil_ec(8.0)["class"] == "severe"


def test_water_restrictions_reach_the_decision_context_as_warnings():
    # A stored water analysis in the FAO-29 slight-to-moderate tier must not vanish from
    # the decision context just because it raised no severe hazard flag.
    from core.irrigation_water_analysis import WaterSample, analyze_water_sample

    water = analyze_water_sample(
        WaterSample(sample_id="w", na=1, ca=2, mg=2, co3=0, hco3=1, ec_dsm=2.0)
    )
    assert water["verdict"] == "suitable_with_restrictions"
    ctx = lab_decision_context(soil=None, water=water)
    assert water["restriction_flags_ar"][0] in ctx["warnings_ar"]
    # analyses stored before the tier existed carry no restriction key
    legacy = {k: v for k, v in water.items() if k != "restriction_flags_ar"}
    assert lab_decision_context(soil=None, water=legacy)["water_lab_available"] is True


def test_low_salinity_infiltration_advisory_reaches_lab_decision_context():
    from core.irrigation_water_analysis import WaterSample, analyze_water_sample

    water = analyze_water_sample(
        WaterSample(sample_id="synthetic", na=2, ca=1, mg=1, co3=0, hco3=1, ec_dsm=0.4)
    )
    assert water["classification"]["infiltration_fao29"]["degree"] == "slight_to_moderate"
    assert water["advisories_ar"]
    soil = {"approved": True, "decision_usable": True}
    ctx = lab_decision_context(soil=soil, water=water)
    for advisory in water["advisories_ar"]:
        assert ctx["warnings_ar"].count(advisory) == 1
    assert ctx["recommendation_gate"] == "allow"
    assert ctx["soil_lab_ready_for_fertilizer"] is True

    # Legacy stored analyses without this optional key still work.
    legacy = {key: value for key, value in water.items() if key != "advisories_ar"}
    assert lab_decision_context(soil=soil, water=legacy)["water_lab_available"] is True


_LOT_REPORT = {
    "sample_id": "sample-1",
    "laboratory": "مختبر الجودة",
    "doc_id": "report-1",
    "version": 2,
    "sampled_on": "2026-06-23",
    "reported_on": "2026-06-25",
    "result": "pass",
}
_LOT_DOCUMENT = {
    "tenant_id": "tenant-a",
    "doc_id": "report-1",
    "category": "lab_result",
    "version": 2,
    "field_id": None,
    "storage_ref": "reports/1.pdf",
}
_LOT_CONTEXT = {
    "tenant_id": "tenant-a",
    "production_date": date(2026, 6, 23),
    "checked_on": date(2026, 6, 25),
}


@pytest.mark.parametrize("result", ["pass", "fail", "inconclusive"])
def test_inventory_lab_records_evidence_without_authorizing_release(result):
    evidence = InventoryLabEvidence.model_validate({**_LOT_REPORT, "result": result})
    assert evidence.result == result
    assert validate_inventory_lab_evidence(evidence, _LOT_DOCUMENT, **_LOT_CONTEXT) is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"sample_id": "   "},
        {"laboratory": "lab\x00name"},
        {"doc_id": ""},
        {"version": True},
        {"version": 0},
        {"version": "2"},
        {"result": "approved"},
        {"approved": True},
        {"sampled_on": "2026-02-30"},
        {"reported_on": "20260625"},
        {"reported_on": "2026-06-22"},
    ],
)
def test_inventory_lab_rejects_invalid_or_self_approved_evidence(invalid):
    with pytest.raises(ValidationError):
        InventoryLabEvidence.model_validate({**_LOT_REPORT, **invalid})


@pytest.mark.parametrize(
    "changes",
    [
        None,
        {"tenant_id": "tenant-b"},
        {"doc_id": "report-2"},
        {"version": 3},
        {"category": "invoice"},
        {"field_id": "soil-field"},
        {"storage_ref": None},
        {"storage_ref": "   "},
    ],
)
def test_inventory_lab_requires_available_matching_lot_document(changes):
    document = None if changes is None else {**_LOT_DOCUMENT, **changes}
    with pytest.raises(ValueError, match="inventory_lab_document_unavailable"):
        validate_inventory_lab_evidence(
            InventoryLabEvidence(**_LOT_REPORT), document, **_LOT_CONTEXT
        )


@pytest.mark.parametrize("changes", [{"sampled_on": "2026-06-22"}, {"reported_on": "2026-06-26"}])
def test_inventory_lab_requires_dates_inside_lot_history(changes):
    evidence = InventoryLabEvidence.model_validate({**_LOT_REPORT, **changes})
    with pytest.raises(ValueError, match="inventory_lab_date_out_of_range"):
        validate_inventory_lab_evidence(evidence, _LOT_DOCUMENT, **_LOT_CONTEXT)
