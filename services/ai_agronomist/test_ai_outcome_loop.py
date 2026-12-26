"""Closed loop, advisor side (CL-02/03/04): past outcomes become evidence for the next answer.

The advisor's grounding text is what its inference reads. These tests change only the outcomes
block and check the grounding text changes with it (CL-T11), that undecided outcomes count as
neither success nor failure (CL-T03/T04), that no rate is invented without a decided outcome
(CL-T05), that an unavailable owner is said (CL-T06), and that the new answer can be traced to
the outcome evidence (CL-T14).
"""

import pytest

from services.ai_agronomist.main import _field_memory_evidence_ids, _grounding_context_text

pytestmark = pytest.mark.unit


def _pack(outcomes):
    return {
        "field_id": "field-1",
        "days": 730,
        "ai_context_summary_ar": "سياق",
        "imagery_timeline": {"total_dates": 0},
        "weather_history": {"available": False},
        "recommendations_context": {"total": 3},
        "outcomes_context": outcomes,
        "readiness": {"warnings": []},
    }


def _outcomes(success, failure, unknown, rate):
    return {
        "available": True,
        "total": success + failure + unknown,
        "summary": {
            "success_rate": rate,
            "by_kind": {"success": success, "failure": failure, "unknown": unknown},
        },
        "source_authority": "decision-service",
    }


def _text(outcomes):
    return _grounding_context_text(
        {
            "rag": [],
            "knowledge_graph": [],
            "canonical_field_state": {"ai_context_pack": _pack(outcomes)},
        }
    )


def test_decided_outcomes_are_in_the_evidence_the_inference_reads():
    txt = _text(_outcomes(2, 1, 1, 0.667))
    assert "نتائج التوصيات السابقة لهذا الحقل" in txt
    assert "محسومة 3: نجحت 2 وفشلت 1 (معدّل 67%)" in txt
    assert "غير محسومة 1" in txt
    assert "لا إثباتٌ سببيّ" in txt


def test_changing_only_the_outcomes_changes_the_evidence():
    good, bad = _text(_outcomes(3, 0, 0, 1.0)), _text(_outcomes(0, 3, 0, 0.0))
    assert good != bad
    assert "نجحت 3 وفشلت 0" in good and "نجحت 0 وفشلت 3" in bad


def test_undecided_outcomes_give_no_rate():
    txt = _text(_outcomes(0, 0, 4, None))
    assert "لا نتيجة محسومة بعد، فلا معدّل نجاح" in txt and "غير محسومة 4" in txt
    assert "معدّل 0%" not in txt


def test_an_unavailable_owner_is_said_as_unavailable():
    txt = _text({"available": False, "total": 0, "unavailable_reason": "outcome_owner_unreachable"})
    assert "نتائج التوصيات السابقة: غير متاحة (outcome_owner_unreachable)" in txt


def test_a_pack_without_the_block_says_unavailable_not_success():
    txt = _grounding_context_text(
        {
            "rag": [],
            "knowledge_graph": [],
            "canonical_field_state": {"ai_context_pack": _pack(None)},
        }
    )
    assert "نتائج التوصيات السابقة: غير متاحة" in txt


def test_the_answer_is_traceable_to_the_outcome_evidence():
    ids = _field_memory_evidence_ids(_pack(_outcomes(2, 1, 1, 0.667)))
    assert "field-memory:field-1:outcomes:4" in ids
    fingerprinted = {**_outcomes(2, 1, 1, 0.667), "evidence_fingerprint": "abc123def4567890"}
    assert "field-memory:field-1:outcomes:4:abc123def4567890" in _field_memory_evidence_ids(
        _pack(fingerprinted)
    )
    assert not any(
        ":outcomes:" in i
        for i in _field_memory_evidence_ids(_pack({"available": False, "total": 0}))
    )


@pytest.mark.parametrize(
    "summary",
    [
        ["success", 2],
        "2 of 3",
        {"success_rate": 0.5, "by_kind": ["success", "failure"]},
        {"success_rate": 0.5, "by_kind": "success=2"},
    ],
)
def test_a_malformed_outcomes_block_is_unavailable_not_an_error(summary):
    block = {"available": True, "total": 3, "summary": summary}
    txt = _text(block)
    assert "نتائج التوصيات السابقة: غير متاحة (outcome_payload_malformed)" in txt
    assert "نجحت" not in txt and "معدّل" not in txt


def test_a_non_finite_rate_is_not_rendered():
    txt = _text(_outcomes(1, 1, 0, float("nan")))
    assert "محسومة 2: نجحت 1 وفشلت 1 (معدّل غير محسوب)" in txt


def test_field_wide_aggregate_is_not_evidence_of_a_similar_previous_recommendation():
    txt = _text(_outcomes(2, 1, 1, 0.667))
    assert "إجمالي الحقل" in txt
    assert "لا يثبت تشابه توصية سابقة" in txt
    assert "وإذا فشلت توصيةٌ مماثلة" not in txt
