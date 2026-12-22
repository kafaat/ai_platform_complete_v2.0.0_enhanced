"""Closed loop, platform side (CL-01): past outcomes reach the advisor's context pack.

The pack carried the field's past recommendations but not what happened after them, so the
advisor wrote its next recommendation without knowing whether the previous ones worked.
``_optional_outcomes`` reads decision-service's reconciled outcomes through the owner's client,
binds them to the tenant and field, and says absence as absence.
"""

import asyncio

import pytest
from api.routers import field_ai_context as ctx
from fastapi import HTTPException

pytestmark = pytest.mark.unit

RECON = {
    "enabled": True,
    "sample_count": 5,
    "unique_decisions": 4,
    "evaluated_count": 3,
    "success_count": 2,
    "success_rate": 0.667,
    "by_source": {"outcome_record": 3, "recommendation_outcomes": 2},
    "by_kind": {"success": 2, "failure": 1, "unknown": 1},
    "source": "store",
}


def _install(monkeypatch, payload=None, error=None, calls=None):
    import api.decision_service_client as client

    async def fake_get(path, *, tenant_id=None, params=None, **_):
        if calls is not None:
            calls.append((path, tenant_id, params))
        if error:
            raise error
        return payload

    monkeypatch.setattr(client, "decision_get_json", fake_get)


def _run(field="f1", tenant="t1"):
    return asyncio.run(ctx._optional_outcomes(field, tenant))


def test_bound_outcomes_reach_the_pack_from_the_owner_unchanged(monkeypatch):
    calls = []
    _install(
        monkeypatch,
        {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": RECON},
        calls=calls,
    )
    block, warn = _run()
    assert warn is None and block["available"] is True and block["total"] == 5
    assert calls == [("/v1/outcomes/reconciled", "t1", {"field_id": "f1"})], (
        "read through the owner"
    )
    assert block["summary"]["success_rate"] == 0.667, "the owner's rate, not a recomputed one"
    assert block["summary"]["by_kind"] == {"success": 2, "failure": 1, "unknown": 1}
    assert block["source_authority"] == "decision-service"
    assert (
        block["causal_claim_permitted"] is False
        and block["learning_auto_adjust_permitted"] is False
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"tenant_id": "other", "field_id": "f1", "outcome_reconciliation": RECON},
        {"tenant_id": "t1", "field_id": "f2", "outcome_reconciliation": RECON},
        {"tenant_id": "t1", "field_id": "f1"},
        None,
    ],
)
def test_outcomes_not_bound_to_this_tenant_and_field_are_not_used(monkeypatch, payload):
    _install(monkeypatch, payload)
    block, warn = _run()
    assert block["available"] is False and "summary" not in block
    assert block["unavailable_reason"] == "outcome_payload_not_bound" and warn


def test_an_unreachable_owner_is_said_not_hidden(monkeypatch):
    _install(monkeypatch, error=HTTPException(502, "decision-service غير متاح"))
    block, warn = _run()
    assert (
        block["available"] is False and block["unavailable_reason"] == "outcome_owner_unreachable"
    )
    assert warn and "نتائج التوصيات السابقة" in warn


def test_an_owner_without_a_store_gives_no_numbers(monkeypatch):
    recon = {**RECON, "source": "unavailable", "sample_count": 0, "success_rate": None}
    _install(monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": recon})
    block, _ = _run()
    assert (
        block["available"] is False and block["unavailable_reason"] == "outcome_store_unavailable"
    )


def test_the_pack_model_and_payload_carry_the_outcomes_block():
    import inspect

    assert "outcomes_context" in ctx.FieldAiContextPack.model_fields
    src = inspect.getsource(ctx.field_ai_context_pack)
    assert '"outcomes_context": outcomes' in src
    assert "await _optional_outcomes(field_id, str(user.tenant_id))" in src


def test_the_outcome_set_has_a_fingerprint_that_changes_with_its_content(monkeypatch):
    def block(by_kind):
        recon = {**RECON, "by_kind": by_kind}
        _install(
            monkeypatch, {"tenant_id": "t1", "field_id": "f1", "outcome_reconciliation": recon}
        )
        return _run()[0]

    a = block({"success": 2, "failure": 1, "unknown": 1})
    b = block({"success": 1, "failure": 2, "unknown": 1})
    assert a["total"] == b["total"], "same count"
    assert a["evidence_fingerprint"] != b["evidence_fingerprint"], (
        "different sets, different fingerprints"
    )
    assert (
        a["evidence_fingerprint"]
        == block({"success": 2, "failure": 1, "unknown": 1})["evidence_fingerprint"]
    )
