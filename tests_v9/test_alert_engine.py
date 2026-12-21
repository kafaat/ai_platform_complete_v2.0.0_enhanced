"""Unit tests: proactive alert engine — operational_truths + change/FVC.

يحرس: تصنيف التنبيهات، ربط change_detection/FVC، وكبح الإنذار الكاذب (ثقة
منخفضة لا تُطلق «حرج»؛ تغطية سحابيّة منخفضة لا تُطلق تدهور/تصحّر).
"""

from __future__ import annotations

import importlib.util
import os
import sys
from types import SimpleNamespace

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")


def _ae():
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    spec = importlib.util.spec_from_file_location(
        "alert_engine", os.path.join(ROOT, "services/sahool-platform/core/alert_engine.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _state(truths, confidence="high", contradictions=None):
    return SimpleNamespace(
        operational_truths=truths, confidence=confidence, contradictions=contradictions or []
    )


@pytest.mark.unit
def test_salinity_critical_fires():
    ae = _ae()
    alerts = ae.evaluate_alerts(_state({"salinity_class": "critical"}))
    sal = [a for a in alerts if a["code"] == "salinity_critical"]
    assert sal and sal[0]["severity"] == "critical"


@pytest.mark.unit
def test_low_confidence_suppresses_critical():
    ae = _ae()
    alerts = ae.evaluate_alerts(_state({"salinity_risk": 0.9}, confidence="low"))
    sal = [a for a in alerts if a["code"] == "salinity_critical"][0]
    assert sal["severity"] == "warning"  # خُفِّض من حرج
    assert "ثقة منخفضة" in sal["message_ar"]


@pytest.mark.unit
def test_change_detection_degradation_and_cloud_suppression():
    ae = _ae()
    healthy = _state({"crop_vigor": 0.7})
    change = {
        "status": "assessed",
        "verdict_withheld": False,
        "comparison": {
            "status": "reported_comparable",
            "reason_codes": [],
            "reported_evidence": {"evidence_id": "pair1"},
        },
        "percentage_denominator": "common_valid_pixels",
        "coverage_pct": 90.0,
        "degraded_grid_pct": 27.0,
        "areas": {"degraded_pct": 30.0, "severe_degraded_pct": 12.0},
    }
    alerts = ae.evaluate_alerts(healthy, change_result=change)
    deg = [a for a in alerts if a["code"] == "spatial_degradation"]
    assert deg and deg[0]["severity"] == "critical"  # severe>=10 ⇒ حرج
    # تغطية منخفضة (سحاب) ⇒ يُكبَح
    cloudy = {**change, "coverage_pct": 30.0, "degraded_grid_pct": 9.0}
    assert not [
        a
        for a in ae.evaluate_alerts(healthy, change_result=cloudy)
        if a["code"] == "spatial_degradation"
    ]


@pytest.mark.unit
def test_fvc_desertification_and_cloud_suppression():
    ae = _ae()
    s = _state({"crop_vigor": 0.7})
    fvc = {"coverage_pct": 95.0, "areas": {"desertification_pct": 55.0}}
    assert [a for a in ae.evaluate_alerts(s, fvc_result=fvc) if a["code"] == "desertification"]
    low_cov = {"coverage_pct": 20.0, "areas": {"desertification_pct": 55.0}}
    assert not [
        a for a in ae.evaluate_alerts(s, fvc_result=low_cov) if a["code"] == "desertification"
    ]


@pytest.mark.unit
def test_healthy_field_no_alerts_and_summary():
    ae = _ae()
    alerts = ae.evaluate_alerts(_state({"crop_vigor": 0.7, "salinity_class": "low"}))
    assert alerts == []
    summ = ae.summarize_alerts(alerts)
    assert summ["total"] == 0 and summ["has_critical"] is False and summ["top_priority"] is None


@pytest.mark.unit
def test_summary_ranks_top_priority():
    ae = _ae()
    alerts = ae.evaluate_alerts(
        _state({"salinity_class": "critical", "crop_vigor": 0.3, "ndvi_trend": "decreasing"})
    )
    summ = ae.summarize_alerts(alerts)
    assert summ["has_critical"] is True
    assert summ["top_priority"]["severity"] == "critical"
    assert summ["by_severity"]["critical"] >= 1


@pytest.mark.unit
def test_engine_wired_into_endpoint():
    # نقطة field-intelligence نُقلت إلى api/routers/field_intelligence.py (تفكيك main،
    # نمط P0) — نبحث في main.py + موجِّهات api/routers معاً (location-agnostic).
    api_dir = os.path.join(ROOT, "services/sahool-platform/api")
    sources = [os.path.join(api_dir, "main.py")]
    routers_dir = os.path.join(api_dir, "routers")
    if os.path.isdir(routers_dir):
        sources += [
            os.path.join(routers_dir, f) for f in os.listdir(routers_dir) if f.endswith(".py")
        ]
    main = "\n".join(open(p, encoding="utf-8").read() for p in sources if os.path.isfile(p))
    assert "from core.alert_engine import evaluate_alerts" in main
    assert '"alerts": alerts' in main and '"alerts_summary"' in main


@pytest.mark.unit
def test_observation_only_does_not_trigger_alert_and_denominator_is_preserved():
    spec = importlib.util.spec_from_file_location(
        "change_detection", os.path.join(ROOT, "services/raster-service/change_detection.py")
    )
    cd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cd)
    ae = _ae()
    before = [[0.8] * 100]
    evidence = {
        "evidence_id": "pair1",
        "sensor_before": "S2",
        "sensor_after": "S2",
        "baseline_before": "05",
        "baseline_after": "05",
        "processing_level_before": "L2A",
        "processing_level_after": "L2A",
        "registration_rmse_px": 0.2,
        "phenology_comparable": True,
    }
    for n in (49, 50, 60, 100):
        after = [[0.2] * 15 + [0.8] * (n - 15) + [None] * (100 - n)]
        raw = cd.detect_change(before, after)
        assert not ae.evaluate_alerts(_state({}), change_result=raw)
        result = cd.detect_change(before, after, comparison_evidence=evidence)
        assert result["degraded_grid_pct"] == 15
        alerts = ae.evaluate_alerts(_state({}), change_result=result)
        if n == 60:
            assert len(alerts) == 1
            assert alerts[0]["coverage_pct"] == 60
            assert alerts[0]["degraded_pct"] == 25
            assert alerts[0]["degraded_grid_pct"] == 15
            assert "من الحقل" not in alerts[0]["message_ar"]
            for key, bad in [
                ("comparison", None),
                ("coverage_pct", float("nan")),
                ("coverage_pct", None),
                ("percentage_denominator", "total_pixels"),
                ("degraded_grid_pct", 30.0),
                ("status", "not_assessable"),
            ]:
                assert not ae.evaluate_alerts(_state({}), change_result={**result, key: bad})
        else:
            assert alerts == []


@pytest.mark.unit
@pytest.mark.parametrize("bad", [None, True, "90", -1, 101, float("inf"), float("nan")])
def test_invalid_fvc_evidence_is_withheld(bad):
    ae = _ae()
    for result in (
        {"areas": {"desertification_pct": 80}},
        {"coverage_pct": bad, "areas": {"desertification_pct": 80}},
        {"coverage_pct": 95, "areas": {"desertification_pct": bad}},
        {"coverage_pct": 95, "areas": [80]},
    ):
        assert not ae.evaluate_alerts(None, fvc_result=result)


@pytest.mark.unit
@pytest.mark.parametrize("coverage", [49.99, 50, 100])
def test_fvc_coverage_boundary_and_evidence(coverage):
    result = {"coverage_pct": coverage, "areas": {"desertification_pct": 80}}
    alerts = _ae().evaluate_alerts(None, fvc_result=result)
    assert bool(alerts) == (coverage >= 50)
    if alerts:
        assert alerts[0]["coverage_pct"] == coverage
        assert alerts[0]["percentage_denominator"] == "valid_pixels"
        assert "من الحقل" not in alerts[0]["message_ar"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("share", "alerts"), [(39.99, False), (40, True), (40.0, True), (100, True), (100.01, False)]
)
def test_fvc_desertification_share_boundaries(share, alerts):
    # Lab receipt c11-1973-v1, A5: the alert starts at exactly 40% and ends at 100%.
    result = {"coverage_pct": 95, "areas": {"desertification_pct": share}}
    found = _ae().evaluate_alerts(None, fvc_result=result)
    assert [a["code"] for a in found] == (["desertification"] if alerts else [])
    if alerts:
        assert found[0]["desertification_pct"] == share


@pytest.mark.unit
@pytest.mark.parametrize(
    "result", [[1], [], ["x"], "assessed", "text", 1, 0.5, ("coverage_pct", 95), True]
)
def test_fvc_result_that_is_not_a_mapping_is_ignored(result):
    # A8: a truthy value that is not a mapping carries no evidence and must not raise.
    assert _ae().evaluate_alerts(None, fvc_result=result) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "desert,expected", [(39.99, False), (40, True), (40.01, True), (100, True)]
)
def test_fvc_desertification_threshold_inclusive(desert, expected):
    result = {"coverage_pct": 75, "areas": {"desertification_pct": desert}}
    alerts = _ae().evaluate_alerts(None, fvc_result=result)
    assert bool(alerts) is expected
    if expected:
        assert alerts[0]["code"] == "desertification"
        assert alerts[0]["severity"] == "warning"
        assert alerts[0]["desertification_pct"] == desert
        assert alerts[0]["percentage_denominator"] == "valid_pixels"
        assert "البكسلات الصالحة" in alerts[0]["message_ar"]


@pytest.mark.unit
@pytest.mark.parametrize("denominator", [None, "total_pixels", "common_valid_pixels", "unknown"])
def test_fvc_explicit_incompatible_denominator_is_withheld(denominator):
    result = {
        "coverage_pct": 75,
        "areas": {"desertification_pct": 60},
        "percentage_denominator": denominator,
    }
    assert not _ae().evaluate_alerts(None, fvc_result=result)


@pytest.mark.unit
@pytest.mark.parametrize(
    "quality",
    [
        {"assessment_status": "not_assessable"},
        {"assessment_status": "unknown"},
        {"assessment_status": None},
        {"note": "تباين NDVI ضئيل (قيم طرفيّة متقاربة) — FVC غير موثوق"},
        {"assessment_status": "assessed", "note": "unreliable"},
        {"assessment_status": "assessed", "assessment_reason": "insufficient_ndvi_contrast"},
    ],
)
def test_fvc_unassessable_or_inconsistent_quality_is_withheld(quality):
    result = {"coverage_pct": 100, "areas": {"desertification_pct": 100}, **quality}
    assert _ae().evaluate_alerts(None, fvc_result=result) == []


# Carrier C15. PR 1935 and PR 1975 each rewrote the desertification block with guards of
# their own, and the FVC producer emits only the second set. Every refusal below sets one
# field and nothing else, so removing any single guard lets its own case through.
_FVC_ALERTING = {"coverage_pct": 100, "areas": {"desertification_pct": 100}}
_FVC_REFUSALS = {
    # PR 1935
    "status-not-assessed": {"status": "not_assessable"},
    "status-none": {"status": None},
    "verdict-withheld": {"verdict_withheld": True},
    # PR 1975
    "assessment-status": {"assessment_status": "not_assessable"},
    "assessment-reason": {"assessment_reason": "insufficient_ndvi_contrast"},
    "note": {"note": "FVC غير موثوق"},
    "denominator": {"percentage_denominator": "total_pixels"},
}


@pytest.mark.unit
@pytest.mark.parametrize("refusal", _FVC_REFUSALS.values(), ids=_FVC_REFUSALS.keys())
def test_each_fvc_refusal_alone_withholds_the_desertification_alert(refusal):
    ae = _ae()
    assert [a["code"] for a in ae.evaluate_alerts(None, fvc_result=_FVC_ALERTING)] == [
        "desertification"
    ]
    assert ae.evaluate_alerts(None, fvc_result={**_FVC_ALERTING, **refusal}) == []


@pytest.mark.unit
def test_fvc_result_that_passes_every_guard_explicitly_still_alerts():
    result = {
        **_FVC_ALERTING,
        "status": "assessed",
        "verdict_withheld": False,
        "assessment_status": "assessed",
        "assessment_reason": None,
        "note": None,
        "percentage_denominator": "valid_pixels",
    }
    (alert,) = _ae().evaluate_alerts(None, fvc_result=result)
    assert alert["code"] == "desertification"
    assert alert["percentage_denominator"] == "valid_pixels"
    assert alert["coverage_pct"] == 100
    assert alert["desertification_pct"] == 100
    assert "100% من البكسلات الصالحة للرصد" in alert["message_ar"]
    assert "تغطية الرصد 100% من الشبكة" in alert["message_ar"]


class _Percent(float):
    """A float subclass, as a numpy scalar is."""


@pytest.mark.unit
@pytest.mark.parametrize("field", ["coverage_pct", "desertification_pct"])
def test_fvc_percentage_of_another_numeric_type_is_withheld(field):
    # Both carried versions read a percentage only when it is exactly an int or a float,
    # which is what a decoded JSON response holds. Anything else is not evidence here.
    result = {"coverage_pct": 100, "areas": {"desertification_pct": 100}}
    if field == "coverage_pct":
        result[field] = _Percent(100)
    else:
        result["areas"][field] = _Percent(100)
    assert _ae().evaluate_alerts(None, fvc_result=result) == []


@pytest.mark.unit
@pytest.mark.parametrize("field", ["note", "assessment_reason"])
def test_fvc_empty_string_quality_field_still_withholds_the_alert(field):
    # A12/A13: the guards ask whether the field is present (``is None``), not whether it is
    # truthy. An empty reason or note is still a reason, so the alert stays withheld.
    ae = _ae()
    assert [a["code"] for a in ae.evaluate_alerts(None, fvc_result=_FVC_ALERTING)] == [
        "desertification"
    ]
    assert ae.evaluate_alerts(None, fvc_result={**_FVC_ALERTING, field: ""}) == []


@pytest.mark.unit
@pytest.mark.parametrize("withheld", [1, "yes", [1], 0.5])
def test_fvc_truthy_verdict_withheld_that_is_not_true_withholds_the_alert(withheld):
    # G22: any truthy verdict_withheld withholds, not only the literal True.
    ae = _ae()
    assert [a["code"] for a in ae.evaluate_alerts(None, fvc_result=_FVC_ALERTING)] == [
        "desertification"
    ]
    assert (
        ae.evaluate_alerts(None, fvc_result={**_FVC_ALERTING, "verdict_withheld": withheld}) == []
    )
