"""The terms a visit is asked for with: the severities in their order, what counts as other terms,
and a renewal that starts from what the visit was asked for with (lab receipt 2185-v1)."""

from itertools import combinations

import pytest
from anomaly_store import is_more_severe, plan_evaluation, plan_renewal, plan_reservation

pytestmark = pytest.mark.unit

# From the mildest to the worst. "info" is no grade of its own: it stands below them all.
GRADES = ("info", "low", "medium", "high", "critical")
DAYS = ("2026-07-01T06:00:00+00:00", "2026-07-02T06:00:00+00:00", "2026-07-03T06:00:00+00:00")


def _terms(severity: str, day: int, run: str = "run") -> dict:
    due = f"2999-07-0{day + 4}T06:00:00+00:00"
    return {
        "detection_run_ref": f"{run}-{day}",
        "severity": severity,
        "reason_codes": ["ndvi_drop"],
        "detected_at": DAYS[day],
        "verification_deadline": due,
    }


@pytest.mark.parametrize(("milder", "worse"), list(combinations(GRADES, 2)))
def test_every_grade_is_worse_than_the_ones_below_it(milder, worse):
    assert is_more_severe({"severity": worse}, {"severity": milder})
    assert not is_more_severe({"severity": milder}, {"severity": worse})
    assert not is_more_severe({"severity": worse}, {"severity": worse})


@pytest.mark.parametrize(("milder", "worse"), list(combinations(GRADES, 2)))
def test_a_visit_given_back_is_asked_for_again_at_its_own_grade(milder, worse):
    payload = {
        **_terms(milder, 0),
        "latest_evaluation": _terms(milder, 2),
        "verification_reservation_released": {"evaluation": _terms(worse, 1)},
    }
    _, after, _ = plan_reservation(
        "triaged", payload, None, idempotency_key="k", reserved_from_version=1
    )
    asked = after["verification_reservation"]["evaluation"]
    assert (asked["severity"], asked["detection_run_ref"]) == (worse, "run-1")


@pytest.mark.parametrize("changed", ["detection_run_ref", "severity", "reason_codes"])
def test_only_other_terms_are_stored_as_the_newest(changed):
    first = _terms("medium", 0)
    assert plan_evaluation("triaged", dict(first), None, evaluation=dict(first)) is None
    other = {"detection_run_ref": "run-9", "severity": "high", "reason_codes": ["ndmi_drop"]}
    new = {**first, changed: other[changed]}
    _, payload, _ = plan_evaluation("triaged", dict(first), None, evaluation=new)
    assert payload["latest_evaluation"] == new


def test_a_visit_dated_again_starts_from_what_it_was_asked_for_with():
    """Not from the first detection, which was milder and due on another day."""
    payload = _terms("low", 0)
    _, payload, _ = plan_reservation(
        "triaged",
        payload,
        None,
        idempotency_key="k",
        reserved_from_version=1,
        evaluation=_terms("high", 1),
    )
    _, payload, _ = plan_renewal("verification_requested", payload, None, idempotency_key="k")
    asked = payload["verification_reservation"]["evaluation"]
    assert (asked["severity"], asked["detection_run_ref"]) == ("high", "run-1")


def test_a_visit_that_has_its_task_keeps_its_terms():
    worse = _terms("critical", 1)
    assert plan_evaluation("triaged", _terms("low", 0), "task-1", evaluation=worse) is None


def test_a_visit_stored_without_its_terms_is_dated_by_the_first_detection():
    """Older rows hold a reservation without an evaluation."""
    _, payload, _ = plan_reservation(
        "triaged", _terms("high", 0), None, idempotency_key="k", reserved_from_version=1
    )
    del payload["verification_reservation"]["evaluation"]
    _, payload, _ = plan_renewal("verification_requested", payload, None, idempotency_key="k")
    asked = payload["verification_reservation"]["evaluation"]
    assert (asked["severity"], asked["detection_run_ref"]) == ("high", "run-0")


@pytest.mark.parametrize("asked", GRADES)
def test_a_visit_with_no_later_reading_is_dated_again_as_it_was(asked):
    """No reading is worse than none, not even than an "info"."""
    assert not is_more_severe(None, {"severity": asked})
    _, payload, _ = plan_reservation(
        "triaged", _terms(asked, 0), None, idempotency_key="k", reserved_from_version=1
    )
    _, payload, _ = plan_renewal("verification_requested", payload, None, idempotency_key="k")
    assert payload["verification_reservation"]["evaluation"]["severity"] == asked
