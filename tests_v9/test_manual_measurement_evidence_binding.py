"""Measured irrigation must retain the confirmation's evidence at independent review."""

from datetime import UTC, datetime, timedelta

import pytest
from api.irrigation_manual_ledger_bridge import ManualVerificationInput, verify_manual_as_applied

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("confirmation", "evidence", "blocker"),
    [
        ({}, ["b" * 64], "CONFIRMATION_EVIDENCE_REQUIRED"),
        ({"evidence_digests": []}, ["b" * 64], "CONFIRMATION_EVIDENCE_REQUIRED"),
        ({"evidence_digests": None}, ["b" * 64], "CONFIRMATION_EVIDENCE_REQUIRED"),
        ({"evidence_digests": ["a" * 64]}, ["b" * 64], "CONFIRMATION_EVIDENCE_NOT_COVERED"),
        ({"evidence_digests": ["a" * 64]}, ["a" * 64, "b" * 64], None),
    ],
)
def test_independent_review_is_bound_to_confirmation_evidence(confirmation, evidence, blocker):
    result = verify_manual_as_applied(
        execution_id="synthetic-pivot-a",
        stored_as_applied={"quality": "measured_meter", "ledger_eligible": True},
        stored_as_applied_digest="c" * 64,
        execution_mode="manual_measured",
        confirmation=confirmation,
        request=ManualVerificationInput(
            as_applied_digest="c" * 64,
            reviewer_id="synthetic-independent-reviewer",
            reviewed_at=datetime.now(UTC) - timedelta(minutes=1),
            evidence_digests=evidence,
            volume_verified=True,
            timing_verified=True,
            field_verified=True,
        ),
    )
    assert result.status == ("rejected" if blocker else "verified")
    assert result.ledger_eligible is (blocker is None)
    assert result.blocking_reasons == ([blocker] if blocker else [])
