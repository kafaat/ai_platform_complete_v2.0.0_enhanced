"""F180-N04 (ADR-0052): decision-service's own review route applies the shared specialist rule.

The platform BFF is not the only caller that can reach ``POST /v1/decisions/{id}/review``; with
SAHOOL_SPECIALTY_ENFORCE on, the owner itself refuses a specialist approval by its creator, with
an unknown creator, or of a decision type outside the policy. The candidate read and the
transition are replaced by plain functions; persistence is proven elsewhere.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytestmark = pytest.mark.unit

TOKEN = "t" * 40
TENANT = "00000000-0000-0000-0000-0000000020b4"


@pytest.fixture
def client(monkeypatch):
    import main
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setattr(main, "agronomic_context_required", lambda: False)
    reviewer = AsyncMock(return_value={"status": "ok", "state": "approved"})
    monkeypatch.setattr(main, "review_decision", reviewer)
    return main, TestClient(main.app), reviewer


def _candidate(monkeypatch, main, decision_type, created_by, decision_value=None):
    async def read(*, tenant_id, decision_id):
        return {
            "status": "ok",
            "decision": {
                "decision_id": decision_id,
                "decision_type": decision_type,
                "created_by": created_by,
                "decision_value": decision_value or {},
            },
        }

    monkeypatch.setattr(main, "get_decision_agronomic_evidence", read)


def _post(http, action="approve", reviewer="u-rev"):
    return http.post(
        "/v1/decisions/dec_s/review",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "X-Tenant-Id": TENANT,
            "X-Reviewed-By": reviewer,
        },
        json={
            "action": action,
            "reason": "checked" if action == "reject" else "",
            "candidate_lineage_id": "lin",
            "decision_value_digest": "a" * 64,
            "idempotency_key": "rev-1",
            "policy_version": "rev/1",
        },
    )


def test_creator_cannot_approve_a_specialist_decision(client, monkeypatch):
    main, http, reviewer = client
    _candidate(monkeypatch, main, "irrigation_plan", "U-Rev")
    response = _post(http)
    assert response.status_code == 403
    assert response.json()["detail"] == {
        "error": "sod_self_approval_refused",
        "specialty": "irrigation",
    }
    reviewer.assert_not_awaited()


def test_unknown_creator_is_refused(client, monkeypatch):
    main, http, reviewer = client
    _candidate(monkeypatch, main, "soil_execution", None)
    assert _post(http).json()["detail"]["error"] == "sod_recorder_unknown"
    reviewer.assert_not_awaited()


def test_type_outside_the_policy_is_refused(client, monkeypatch):
    main, http, reviewer = client
    _candidate(monkeypatch, main, "drone_release", "u-other")
    assert _post(http).json()["detail"]["error"] == "specialty_policy_unknown_decision_type"
    reviewer.assert_not_awaited()


def test_generic_recommendation_declaring_a_herbicide_is_governed(client, monkeypatch):
    main, http, reviewer = client
    _candidate(monkeypatch, main, "recommendation", "u-rev", {"operation_type": "herbicide_spot"})
    assert _post(http).status_code == 403
    reviewer.assert_not_awaited()


def test_independent_approver_reaches_the_transition(client, monkeypatch):
    main, http, reviewer = client
    _candidate(monkeypatch, main, "irrigation", "u-recommender")
    assert _post(http).status_code == 200
    reviewer.assert_awaited_once()


def test_non_specialist_type_keeps_the_owner_rules(client, monkeypatch):
    main, http, reviewer = client
    _candidate(monkeypatch, main, "crop_decision_candidate", "u-rev")
    # Self-approval here is decided by review_decision (single-operator exception), not refused early.
    assert _post(http).status_code == 200


def test_reject_and_switch_off_read_nothing(client, monkeypatch):
    main, http, reviewer = client

    async def must_not_read(**kwargs):
        raise AssertionError("no candidate read expected")

    monkeypatch.setattr(main, "get_decision_agronomic_evidence", must_not_read)
    assert _post(http, action="reject").status_code == 200
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "0")
    assert _post(http).status_code == 200
