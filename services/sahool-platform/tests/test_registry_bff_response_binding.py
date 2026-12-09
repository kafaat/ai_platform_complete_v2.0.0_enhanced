"""Counterfactual backend replies must match the authenticated command boundary.

These deliberately fabricated replies exercise BFF defense in depth. They do not
stand in for the separate PostgreSQL tests of actual tenant isolation.
"""

from __future__ import annotations

import copy

import api.decision_service_client as client
import api.main  # noqa: F401 -- initialize the platform before its routers
import api.routers.decision_review as boundary
import pytest
from core.canonical_schemas import UserRole, UserSchema
from fastapi import HTTPException

pytestmark = pytest.mark.unit

USER = UserSchema(
    user_id="registry-operator",
    tenant_id="00000000-0000-0000-0000-000000001111",
    role=UserRole.OWNER,
    name_ar="اختبار عقد",
)

CASES = {
    "execute": {
        "client": "create_execution_request",
        "handler": "create_authorized_execution_request",
        "identifier": {"dispatch_authorization_id": "auth-1"},
        "request_model": "ExecutionRequest",
        "payload": {
            "dispatch_authorization_id": "auth-1",
            "execution_plan_id": "plan-1",
            "decision_id": "decision-1",
            "target_type": "task",
            "target_id": "task-1",
            "operation_type": "inspection",
            "idempotency_key": "execute-1",
        },
        "response": {
            "dispatch_authorization_id": "auth-1",
            "execution_plan_id": "plan-1",
            "decision_id": "decision-1",
            "target_type": "task",
            "target_id": "task-1",
            "operation_type": "inspection",
            "execution_state": "queued",
            "execution_request_id": "execution-1",
            "requested_by": USER.user_id,
            "requested_at": "2026-12-06T00:00:00+00:00",
        },
        "bound_fields": ["dispatch_authorization_id", "requested_by"],
    },
    "claim": {
        "client": "claim_model_registry_activation_command",
        "handler": "claim_registry_activation_command_bff",
        "identifier": {"activation_command_id": "activation-1"},
        "request_model": "RegistryActivationClaim",
        "payload": {"adapter_id": "adapter-1", "delivery_token": "local-proof"},
        "response": {
            "activation_command_id": "activation-1",
            "activation_claim_id": "claim-1",
            "adapter_id": "adapter-1",
            "claim_state": "claimed",
        },
        "bound_fields": ["activation_command_id", "adapter_id"],
    },
    "receipt": {
        "client": "record_model_registry_activation_receipt",
        "handler": "record_registry_activation_receipt_bff",
        "identifier": {"activation_command_id": "activation-1"},
        "request_model": "RegistryActivationReceipt",
        "payload": {
            "adapter_id": "adapter-1",
            "delivery_token": "local-proof",
            "receipt_state": "activated",
            "active_artifact_uri": "memory://candidate",
            "active_artifact_digest": "A" * 64,
            "idempotency_key": "receipt-1",
        },
        "response": {
            "activation_command_id": "activation-1",
            "activation_receipt_id": "receipt-1",
            "adapter_id": "adapter-1",
            "recorded_by": USER.user_id,
            "receipt_state": "activated",
            "active_artifact_digest": "a" * 64,
        },
        "bound_fields": [
            "activation_command_id",
            "adapter_id",
            "recorded_by",
            "active_artifact_digest",
        ],
    },
    "rollback": {
        "client": "create_model_registry_rollback_command",
        "handler": "create_registry_rollback_command_bff",
        "identifier": {"activation_receipt_id": "receipt-1"},
        "request_model": "RegistryRollbackCommand",
        "payload": {"reason": "regression test", "idempotency_key": "rollback-1"},
        "response": {
            "activation_receipt_id": "receipt-1",
            "rollback_command_id": "rollback-1",
            "requested_by": USER.user_id,
            "command_state": "queued",
        },
        "bound_fields": ["activation_receipt_id", "requested_by"],
    },
}


def reply_for(case, *, replay=False):
    return {
        "authoritative": True,
        "persisted": True,
        "tenant_id": str(USER.tenant_id),
        "replay": replay,
        **copy.deepcopy(CASES[case]["response"]),
    }


async def invoke(monkeypatch, case, reply):
    spec = CASES[case]

    async def counterfeit(*args, **kwargs):
        assert kwargs["tenant_id"] == str(USER.tenant_id)
        actor = kwargs.get("requested_by", kwargs.get("recorded_by"))
        if actor is not None:
            assert actor == USER.user_id
        return reply

    monkeypatch.setattr(client, spec["client"], counterfeit)
    return await getattr(boundary, spec["handler"])(
        **spec["identifier"],
        req=getattr(boundary, spec["request_model"])(**spec["payload"]),
        user=USER,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("replay", [False, True])
async def test_matching_first_and_replayed_reply_is_accepted(monkeypatch, case, replay):
    result = await invoke(monkeypatch, case, reply_for(case, replay=replay))
    assert result["replay"] is replay


MISMATCHES = [
    (case, field, missing)
    for case, spec in CASES.items()
    for field in ["tenant_id", *spec["bound_fields"]]
    for missing in [False, True]
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case,field,missing", MISMATCHES)
async def test_unbound_backend_identity_fails_closed(monkeypatch, case, field, missing):
    reply = reply_for(case)
    if missing:
        reply.pop(field)
    else:
        reply[field] = "00000000-0000-0000-0000-000000002222" if field == "tenant_id" else "other"
    with pytest.raises(HTTPException) as error:
        await invoke(monkeypatch, case, reply)
    assert error.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("flag", ["authoritative", "persisted"])
async def test_unproven_reply_still_fails_closed(monkeypatch, case, flag):
    reply = reply_for(case)
    reply[flag] = False
    with pytest.raises(HTTPException) as error:
        await invoke(monkeypatch, case, reply)
    assert error.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,field",
    [
        ("execute", "execution_request_id"),
        ("claim", "activation_claim_id"),
        ("receipt", "activation_receipt_id"),
        ("rollback", "rollback_command_id"),
    ],
)
async def test_persisted_identity_is_required(monkeypatch, case, field):
    reply = reply_for(case)
    reply.pop(field)
    with pytest.raises(HTTPException) as error:
        await invoke(monkeypatch, case, reply)
    assert error.value.status_code == 503
