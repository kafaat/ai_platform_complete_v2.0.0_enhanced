"""Mixed disease and nutrient symptoms require independent confirmation."""

import pytest
from api.disease_diagnosis import diagnose

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "symptoms", [["orange_pustules"], ["insects_on_leaves", "sticky_honeydew"]]
)
def test_both_assessments_are_required_across_candidate_rankings(symptoms):
    result = diagnose(
        "wheat", [*symptoms, "general_yellowing", "old_leaves_affected", "stunted_growth"]
    )
    assert len(result.candidates) == 2
    assert "مختبري" in result.next_step_ar and "مهندس" in result.next_step_ar
    assert "الأرجح" not in result.next_step_ar
    assert not any(item["is_calibrated"] for item in result.to_dict()["candidates"])


def test_absent_matching_symptoms_requests_observation_not_treatment():
    result = diagnose("wheat", ["nonexistent_symptom"])
    assert not result.candidates
    assert "scouting pin" in result.next_step_ar
