"""اختبار نقطتَي المعايرة (routers/calibration) — استدعاء مباشر.

يثبت: (أ) قائمة الملفّات (عامّ + 5 مناطق) مع validated_count=0 الآن؛ (ب) ملفّ منطقة
واحدة (عربيّة مقبولة)؛ (ج) المجهولة ⇒ عامّ. بلا شبكة/قاعدة.
"""

import api.main  # noqa: F401 — تهيئة api.main قبل استيراد الموجِّه
import pytest
from api.api_models import (
    EvidenceRecord,
    FeedbackRequest,
    OutcomeRecord,
    ProposeValuesRequest,
)
from api.evidence_registry import aggregate_evidence
from api.routers.calibration import (
    compute_learning_feedback,
    get_region_calibration,
    list_calibration,
    propose_region_values,
)
from core.canonical_schemas import UserRole, UserSchema

pytestmark = pytest.mark.unit

_USER = UserSchema(
    user_id="u-cal",
    tenant_id="00000000-0000-0000-0000-000000000002",
    role=UserRole.OWNER,
    name_ar="معايرة",
)


def test_list_calibration():
    out = list_calibration(user=_USER)
    assert "generic" in out
    assert len(out["regions"]) == 5
    assert out["validated_count"] == 0  # لا منطقة مُعايَرة بعد
    assert out["generic"]["validated"] is False


def test_get_region_arabic():
    out = get_region_calibration(region="الجوف", user=_USER)
    assert out["region"] == "jawf"
    assert out["validated"] is False


def test_unknown_region_generic():
    out = get_region_calibration(region="nowhere", user=_USER)
    assert out["region"] == "_generic"


def test_evidence_aggregation_counts_only_evaluated_outcomes():
    # POST /calibration/{region}/evidence was retired (#1766, route budget); the aggregation it
    # wrapped feeds GET .../evidence/persisted and adapt-from-evidence, so it is tested directly.
    out = aggregate_evidence(
        "jawf",
        [
            OutcomeRecord(
                n_evaluated=4, n_success=3, success_flags=["irrigation_followed"]
            ).model_dump(),
            OutcomeRecord(n_evaluated=0, n_success=0).model_dump(),  # فارغة لا تُحتسب
        ],
    )
    assert out["region"] == "jawf"
    assert out["sample_count"] == 1
    assert out["evidence_level"] == "field_preliminary"
    assert out["success_flag_counts"]["irrigation_followed"] == 1


def test_feedback_endpoint_suggests_no_auto_adjust():
    req = FeedbackRequest(
        evidence_records=[
            EvidenceRecord(region="jawf", evidence_level="none", sample_count=0),
            EvidenceRecord(
                region="ibb", evidence_level="field_verified", sample_count=40, success_rate=0.9
            ),
        ]
    )
    out = compute_learning_feedback(req=req, user=_USER)
    assert out["auto_adjust"] is False
    assert "jawf" in out["summary"]["regions_needing_data"]
    assert out["regions"][0]["region"] == "jawf"  # الأولويّة الأعلى أوّلاً


@pytest.mark.parametrize(
    ("retired", "replacement"),
    [
        (
            "/api/v1/calibration/{region}/adapt",
            ("POST", "/api/v1/calibration/{region}/adapt-from-evidence"),
        ),
        (
            "/api/v1/calibration/{region}/evidence",
            ("GET", "/api/v1/calibration/{region}/evidence/persisted"),
        ),
    ],
)
def test_the_request_payload_calibration_routes_are_retired(retired, replacement):
    # #1766 retired these two proposal-only routes to stay inside the platform route budget.
    # They worked on request payloads; their replacements read stored outcomes instead.
    import api.main as main

    registered = {
        (method, getattr(r, "path", None))
        for r in main.app.routes
        for method in (getattr(r, "methods", None) or set())
    }
    assert ("POST", retired) not in registered
    assert replacement in registered


def test_adapt_gate_opens_only_for_reviewed_evidence():
    """البوّابةُ نفسها تفتح حين يأتي الدليلُ من السجلّ بمراجعة مُثبَتة (لا من حمولة عميل)."""
    from api.adaptive_calibration import propose_calibration_adjustment
    from api.calibration import get_calibration
    from api.evidence_registry import aggregate_evidence

    samples = [{"n_evaluated": 1, "n_success": 1, "success_flags": []} for _ in range(40)]
    unreviewed = aggregate_evidence("jawf", samples)
    reviewed = aggregate_evidence("jawf", samples, reviewed=True)
    prof = get_calibration("jawf").to_dict()
    assert (
        propose_calibration_adjustment(prof, unreviewed, mean_stress_delta=2.0)["status"] == "gated"
    )
    ok = propose_calibration_adjustment(prof, reviewed, mean_stress_delta=2.0)
    assert ok["status"] == "auto_apply_eligible"
    assert ok["proposals"][0]["proposed"] < ok["proposals"][0]["current"]


def test_propose_values_accepts_good():
    req = ProposeValuesRequest(raw_fraction=0.5, source_ar="قياس ميدانيّ — مأرب")
    out = propose_region_values(region="marib", req=req, user=_USER)
    assert out["region"] == "marib"
    assert out["accepted"] == {"raw_fraction": 0.5}
    assert out["rejected"] == []
    assert out["validated"] is True
    assert out["ready_to_persist"] is True
    assert out["calibrated"] is False  # لا يكتب آليّاً


def test_propose_values_rejects_bad():
    req = ProposeValuesRequest(raw_fraction=0.9)  # خارج المدى
    out = propose_region_values(region="marib", req=req, user=_USER)
    assert out["accepted"] == {}
    assert out["rejected"][0]["field"] == "raw_fraction"
    assert out["validated"] is False
    assert out["ready_to_persist"] is False
