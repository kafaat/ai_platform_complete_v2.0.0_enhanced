"""Synthetic owner records only. No engineering decision is issued here."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from xml.etree import ElementTree as ET

import pytest

from shared.farmland_operations import EngineeringException, Outage, Scope, reliability
from shared.farmland_operations.plan import Alignment, DesignRelease, plan_svg

pytestmark = pytest.mark.unit
A = Scope("a", "field", "pump")
B = replace(A, tenant="b")
T = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
END = T + 24 * H


def outage(i, start, end):
    return Outage(A, str(i), T + start * H, None if end is None else T + end * H)


def review(*args, complete=True):
    return reliability(A, T, END, list(args), complete=complete)


def test_reliability_known_cohort_carry_in_and_half_open_end():
    r = review(
        outage(1, 13, 16), outage(2, 7, 8), outage(3, -1, 2), outage(4, 24, 25), outage(5, -3, 0)
    )
    assert r["mtbf_h"] == 9 and r["mttr_h"] == 2
    assert r["availability"] == 0.75
    assert r["observed_failures"] == r["completed_repairs"] == 2


@pytest.mark.parametrize("end", [None, 25])
def test_unfinished_suppresses_restoration_statistic(end):
    r = review(outage(1, 1, 2), outage(2, 23, end))
    assert r["mtbf_h"] == 11 and r["mttr_h"] is None
    assert r["availability"] == pytest.approx(22 / 24)


def test_known_no_failure_differs_from_absent_history():
    assert review()["availability"] == 1
    assert review()["mtbf_h"] is review()["mttr_h"] is None
    for field in ("availability", "mtbf_h", "mttr_h"):
        assert review(outage(1, 1, 2), complete=False)[field] is None


def test_local_offset():
    offset = timezone(timedelta(hours=3))
    record = Outage(A, "a", T.astimezone(offset), END)
    assert review(record)["availability"] == 0
    assert review(record)["mttr_h"] == 24


@pytest.mark.parametrize(
    "bad",
    [
        outage(1, 9, 10),
        outage(2, 2, 6),
        outage(2, 3, 3),
        outage(2, 4, 3),
        replace(outage(2, 9, 10), scope=B),
        replace(outage(2, 3, 5), failed_at=T.replace(tzinfo=None)),
    ],
)
def test_ambiguous_evidence_rejected(bad):
    with pytest.raises(ValueError):
        review(outage(1, 0, 3), bad)


@pytest.mark.parametrize(
    "when,status",
    [
        (T - H, "not_effective"),
        (T, "exception_only"),
        (END - H, "exception_only"),
        (END, "not_effective"),
    ],
)
def test_exceptions_are_never_compliance(when, status):
    record = EngineeringException(A, "S3", "D2", "id", "approver", "reason", T, END)
    result = record.assess(A, "S3", "D2", when)
    assert result["status"] == status and result["compliant"] is False
    if when == T:
        assert result["decision_id"] == "id" and result["valid_until"] == END


@pytest.mark.parametrize("args", [(B, "S3", "D2"), (A, "S2", "D2"), (A, "S3", "D1")])
def test_unrelated_exceptions_do_not_expose_owner_fields(args):
    record = EngineeringException(A, "S3", "D2", "id", "approver", "reason", T, END)
    assert record.assess(*args, T) == {"status": "outside_scope", "compliant": False}


def test_revoke_at_boundary():
    record = EngineeringException(A, "S3", "D2", "id", "approver", "reason", T, END, T + H)
    assert record.assess(A, "S3", "D2", T + H)["status"] == "revoked"


@pytest.mark.parametrize(
    "bad",
    [
        dict(reason=""),
        dict(approver="  "),
        dict(valid_until=T),
        dict(valid_from=T.replace(tzinfo=None)),
    ],
)
def test_invalid_exception(bad):
    record = EngineeringException(A, "S3", "D2", "id", "approver", "reason", T, END)
    with pytest.raises(ValueError):
        replace(record, **bad).assess(A, "S3", "D2", T)


DESIGN = Alignment(A, "D&2", 32638, ((500000, 1500000), (500100, 1500020)))
RELEASE = DesignRelease(A, DESIGN.revision, DESIGN.digest(), "<synthetic>")


def test_owner_bound_plan_has_metric_spacing_and_inverted_vertical_axis():
    def owner(scope):
        assert scope == A
        return RELEASE

    value = plan_svg(A, DESIGN, 1000, current_release=owner)
    root = ET.fromstring(value)
    assert root.attrib["width"] == "210mm"
    assert root.find("{*}polyline").get("points") == "15.0,60.0 115.0,40.0"
    assert json.loads(root.find("{*}metadata").text)["release"]["decision_ref"] == "<synthetic>"
    assert "EPSG:32638" in value and "1:1000" in value and "D&amp;2" in value
    assert "<synthetic>" not in value


@pytest.mark.parametrize(
    "decision",
    [
        None,
        replace(RELEASE, scope=B),
        replace(RELEASE, revision="D1"),
        replace(RELEASE, decision_ref=""),
    ],
)
def test_missing_or_unrelated_release(decision):
    with pytest.raises(ValueError):
        plan_svg(A, DESIGN, 1000, current_release=lambda _: decision)


@pytest.mark.parametrize(
    "bad",
    [
        dict(epsg=4326),
        dict(scope=B),
        dict(east_north_m=((500000, 0), (500050, 1))),
        dict(east_north_m=((500000, 0), (float("nan"), 0))),
        dict(east_north_m=((500000, 0), (500000, 0))),
    ],
)
def test_revised_or_invalid_alignment_rejected(bad):
    with pytest.raises(ValueError):
        plan_svg(A, replace(DESIGN, **bad), 1000, current_release=lambda _: RELEASE)


@pytest.mark.parametrize("scale", [False, 1, 0, -1, 1.5])
def test_no_automatic_rescaling(scale):
    with pytest.raises(ValueError):
        plan_svg(A, DESIGN, scale, current_release=lambda _: RELEASE)


@pytest.mark.parametrize("value", [10**400, True, float("inf")])
def test_bad_coordinate_fails_before_owner_lookup(value):
    plan = replace(DESIGN, east_north_m=((500000, 0), (value, 0)))
    with pytest.raises(ValueError, match="grid"):
        plan_svg(A, plan, 1000, current_release=lambda _: pytest.fail("unexpected lookup"))
