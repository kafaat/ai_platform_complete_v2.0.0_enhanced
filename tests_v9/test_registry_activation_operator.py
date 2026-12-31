"""Operator to real platform routes, replacing only the decision-service transport."""

from __future__ import annotations

import asyncio
import io
import json
import secrets
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from scripts.ops import registry_activation as operator

pytestmark = pytest.mark.unit
TENANT = "97325d30-c174-468c-9c7a-ca37b98d2067"
ARTIFACT = {
    "receipt_state": "activated",
    "active_artifact_uri": "s3://registry/artifact",
    "active_artifact_digest": "a" * 64,
    "registry_version": "10",
}


@pytest.fixture
def platform(monkeypatch, capsys):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    monkeypatch.delenv("DENYLIST_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    from api import decision_service_client as ds
    from api import platform_runtime as runtime
    from api.routers import decision_review, me
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(me.router)
    app.include_router(decision_review.router)
    secret = secrets.token_hex(32)
    monkeypatch.setattr(runtime, "JWT_SECRET", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_KEY", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_ALGORITHM", "HS256")
    monkeypatch.setattr(runtime, "_DB_POOL", None)
    monkeypatch.setattr(runtime, "_DENYLIST", runtime.InMemoryDenylist())
    monkeypatch.setenv("SAHOOL_PLATFORM_URL", "https://platform.test")
    delivery = secrets.token_hex(32)
    monkeypatch.setenv("REGISTRY_ADAPTER_ID", "registry-adapter")
    monkeypatch.setenv("REGISTRY_DELIVERY_TOKEN", delivery)
    row = {
        "activation_review_id": "review",
        "activation_command_id": "command",
        "decision_state": "promotion_eligible",
        "review_decision": "approved",
        "target_environment": "staging",
        "candidate_artifact_digest": ARTIFACT["active_artifact_digest"],
        "internal": "private-details",
    }
    writes, rows, override = [], [row], {}

    async def get(path, *, tenant_id, params):
        assert path == "/v1/learning/calibration-dataset"
        assert tenant_id == TENANT and params["model_id"] == "irrigation"
        assert params["feature_set_id"] == "field"
        return dict(
            tenant_id=tenant_id,
            model_id="irrigation",
            feature_set_id="field",
            dataset_fingerprint="b" * 64,
            model_history=rows,
            read_only=True,
            authoritative=True,
            persisted=True,
            items=[],
            count=0,
        )

    async def post(path, payload, *, tenant_id, **identity):
        assert tenant_id == TENANT
        assert not {"tenant_id", "user_id", "recorded_by", "requested_by"}.intersection(payload)
        replay = (path, payload, identity) in writes
        writes.append((path, payload, identity))
        proof = dict(
            tenant_id=tenant_id,
            authoritative=True,
            persisted=True,
            accepted=True,
            status="ok",
            replay=replay,
            activation_command_id="command",
        )
        if path == "/v1/learning/activation-commands/command/claim":
            assert not identity and payload == dict(
                adapter_id="registry-adapter", delivery_token=delivery
            )
            proof.update(
                activation_claim_id="claim", adapter_id=payload["adapter_id"], claim_state="claimed"
            )
        elif path == "/v1/learning/activation-commands/command/receipt":
            assert identity == {"recorded_by": "reviewer"}
            assert payload["delivery_token"] == delivery
            assert payload["idempotency_key"] == "activation-receipt:command"
            proof.update(
                activation_claim_id="claim",
                activation_receipt_id="receipt",
                **identity,
                adapter_id=payload["adapter_id"],
                receipt_state=payload["receipt_state"],
                active_artifact_digest=payload["active_artifact_digest"],
            )
            row.update(activation_receipt_id="receipt", activation_state=payload["receipt_state"])
        else:
            assert path == "/v1/learning/activation-receipts/receipt/rollback-command"
            assert identity == {"requested_by": "reviewer"}
            assert payload == dict(reason="regression", idempotency_key="rollback:receipt")
            proof.update(
                rollback_command_id="rollback",
                activation_receipt_id="receipt",
                command_state="queued",
                **identity,
            )
        return {**proof, **override}

    monkeypatch.setattr(ds, "decision_get_json", get)
    monkeypatch.setattr(ds, "decision_post_json", post)
    monkeypatch.setattr(
        operator, "run", partial(operator.run, transport=httpx.ASGITransport(app=app))
    )

    def invoke(*command, raw="", tenant=TENANT, role="owner", error=None):
        token = runtime.create_token(UserSchema("reviewer", TENANT, UserRole(role), "reviewer"))
        monkeypatch.setenv("SAHOOL_OPERATOR_TOKEN", token)
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        status = operator.main(
            ["--tenant", tenant, "--model", "irrigation", "--feature-set", "field", *command]
        )
        out, err = capsys.readouterr()
        assert all(secret not in out + err for secret in (token, delivery, "private-details"))
        if error:
            assert status == 1 and not out and error in err, (out, err)
        else:
            assert status == 0 and not err, err
            return json.loads(out)

    return SimpleNamespace(invoke=invoke, writes=writes, row=row, rows=rows, override=override)


def test_review_claim_receipt_and_queue_rollback(platform):
    call = platform.invoke
    assert call("list")[0]["activation_command_id"] == "command"
    assert call("claim", "command")["activation_claim_id"] == "claim"
    assert call("claim", "command")["replay"] is True
    receipt = ("receipt", "command", "--claim-id", "claim")
    assert call(*receipt, raw=json.dumps(ARTIFACT))["activation_receipt_id"] == "receipt"
    assert call(*receipt, raw=json.dumps(ARTIFACT))["replay"] is True
    call("claim", "command", error="already has a receipt")
    assert call("rollback", "receipt", raw="regression")["command_state"] == "queued"
    assert call("rollback", "receipt", raw="regression")["replay"] is True
    assert len(platform.writes) == 6


def test_owner_in_the_expected_tenant_and_unique_review_required(platform):
    call = partial(platform.invoke, "claim", "command")
    call(tenant="another", error="expected tenant owner")
    call(role="manager", error="expected tenant owner")
    platform.row["review_decision"] = "rejected"
    call(error="Expected one reviewed")
    platform.row["review_decision"] = "approved"
    platform.rows.append(dict(platform.row))
    call(error="Expected one reviewed")
    assert not platform.writes


def test_refuse_unproven_or_injected_observations(platform):
    call = partial(platform.invoke, "receipt", "command", "--claim-id", "claim")
    call(raw=json.dumps(dict(ARTIFACT, active_artifact_digest="d" * 64)), error="differs")
    call(raw=json.dumps(dict(ARTIFACT, tenant_id="other")), error="Incomplete")
    call(
        raw=json.dumps(dict(ARTIFACT, active_artifact_uri="https://store/object?signature=secret")),
        error="signed artifact",
    )
    call(raw='{"receipt_state":"failed"}', error="needs a reason")
    assert not platform.writes
    result = call(raw='{"receipt_state":"failed","failure_reason":"deployment rejected"}')
    assert result["receipt_state"] == "failed"
    platform.invoke("rollback", "receipt", raw="regression", error="Expected activation")
    assert len(platform.writes) == 1


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"tenant_id": "other"}, "Platform HTTP 503"),
        ({"recorded_by": "other"}, "Platform HTTP 503"),
        ({"activation_claim_id": "different"}, "Unverified write"),
        ({"accepted": False}, "Unverified write"),
    ],
)
def test_mismatched_receipt_proof_fails_closed(platform, override, error):
    platform.override.update(override)
    platform.invoke(
        "receipt", "command", "--claim-id", "claim", raw=json.dumps(ARTIFACT), error=error
    )
    assert len(platform.writes) == 1


@pytest.mark.parametrize(
    "origin", ["http://platform.test", "https://user@platform.test", "https://platform.test/x"]
)
def test_reject_unsafe_origin(monkeypatch, origin):
    monkeypatch.setenv("SAHOOL_OPERATOR_TOKEN", secrets.token_hex())
    monkeypatch.setenv("SAHOOL_PLATFORM_URL", origin)
    with pytest.raises(operator.Refused, match="HTTPS"):
        asyncio.run(operator.run(SimpleNamespace(action="list")))


def test_never_forward_credentials_across_redirect(monkeypatch):
    monkeypatch.setenv("SAHOOL_OPERATOR_TOKEN", secrets.token_hex())
    monkeypatch.setenv("SAHOOL_PLATFORM_URL", "https://platform.test")
    hosts = []

    def redirect(request):
        hosts.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://elsewhere.test/"})

    with pytest.raises(operator.Refused, match="Platform HTTP 307"):
        asyncio.run(
            operator.run(SimpleNamespace(action="list"), transport=httpx.MockTransport(redirect))
        )
    assert hosts == ["platform.test"]
