"""Inspection references can only create a plan, never execute one."""

from __future__ import annotations

import pytest
from api.equipment_models import MaintenanceRequest
from pydantic import ValidationError

pytestmark = pytest.mark.unit

REFERENCE = {
    "field_id": "synthetic-field",
    "task_id": "1d0a6e7c-1111-4444-8888-6e9a1d2b3456",
    "evidence_version": 1,
    "digest": "a" * 64,
    "approval_revision": 3,
}


def test_current_reference_round_trips_as_a_plan():
    req = MaintenanceRequest(kind="repair", inspection_reference=REFERENCE)
    assert req.status == "planned"
    assert req.model_dump(mode="json")["inspection_reference"] == REFERENCE


@pytest.mark.parametrize(
    "change",
    [
        {"status": "done"},
        {"status": "cancelled"},
        {"performed_date": "2026-01-01"},
        {"kind": "breakdown"},
        {"inspection_reference": REFERENCE | {"evidence_version": True}},
        {"inspection_reference": REFERENCE | {"approval_revision": 0}},
        {"inspection_reference": REFERENCE | {"digest": "not-a-digest"}},
        {"inspection_reference": REFERENCE | {"tenant_id": "spoofed"}},
    ],
)
def test_reference_does_not_authorize_execution_or_accept_malformed_evidence(change):
    with pytest.raises(ValidationError):
        MaintenanceRequest.model_validate(
            {"kind": "repair", "inspection_reference": REFERENCE} | change
        )


def test_legacy_maintenance_can_still_log_completed_work_without_a_reference():
    req = MaintenanceRequest(kind="repair", status="done", performed_date="2026-01-01")
    assert req.status == "done"
    assert req.model_dump(mode="json", exclude={"inspection_reference"}) == {
        "kind": "repair",
        "status": "done",
        "scheduled_date": None,
        "performed_date": "2026-01-01",
        "cost_usd": None,
        "notes": None,
    }
