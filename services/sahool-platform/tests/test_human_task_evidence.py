"""Checks on the task binding after the database reads have completed."""

from datetime import UTC, datetime, timedelta

import pytest
from api.water_decision_bridge import attach_task_evidence, task_source_revision
from api.water_ledger_compute import ledger_today


@pytest.mark.parametrize(
    "change", ["none", "revision", "identity", "absent", "snapshot", "weather"]
)
def test_human_irrigation_task_retains_original_ledger(change):
    now = datetime.now(UTC)
    ledger = dict(ledger_id="first", ledger_date=ledger_today(), updated_at=now)
    source = dict(
        ledger_id="first", ledger_revision=now.isoformat(), maximum_safe_depth_mm_event=10
    )
    if change == "revision":
        source["ledger_revision"] = (now + timedelta(microseconds=1)).isoformat()
    if change == "identity":
        source["ledger_id"] = "replacement"
    if change == "absent":
        ledger["ledger_date"] -= timedelta(days=1)
    refs = dict(
        policy_version="v1", weather_snapshot_id="different" if change == "weather" else "wx"
    )
    snapshot = None if change == "snapshot" else dict(task_source=source, dispatch_evidence=refs)
    candidate = dict(
        provenance=dict(et0="wx"), recommendation=dict(application={"gross_refill_mm": 4})
    )
    attach_task_evidence(candidate, "v1", ledger, snapshot)
    assert ("task_source" in candidate) == (change == "none")
    assert ("dispatch_evidence" in candidate) == (change == "none")


def test_a_safe_replacement_or_removed_assignment_changes_the_proof():
    first = dict(water_source_id="a", water_quality_sample_id="1", status="ok")
    second = dict(water_source_id="b", water_quality_sample_id="2", status="ok")

    def rev(*sources):
        return task_source_revision(dict(mode="server_bound_sources", source_verdicts=sources))

    assert rev(first, second) == rev(second, first)
    assert rev(first) != rev(first | {"water_quality_sample_id": "3"})
    assert rev(first) != rev(second)
    assert rev(first) != task_source_revision(dict(mode="unbound_no_active_source_assignment"))
