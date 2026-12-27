"""Weakenings of #1772's service-contract repairs that no test caught (hospital review of #1772).

Each case pins one property the patch relies on:
- the BFF accepts a decision-service proof only when `authoritative` and `persisted` are the
  literal `True`, not merely truthy;
- refresh-token revocation without a backend raises instead of returning as if revoked;
- a registry claim names its tenant, which the BFF binding compares with the caller's.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

pytest.importorskip("fastapi")

from fastapi import HTTPException  # noqa: E402

_TENANT = "11111111-2222-4333-8444-555555555555"


def _load(name: str, relative: str):
    """Load one service module by path under a unique name (several services share names)."""
    spec = importlib.util.spec_from_file_location(f"_review_1772_{name}", _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def client():
    return _load(
        "decision_service_client", "services/sahool-platform/api/decision_service_client.py"
    )


def _proof(**overrides):
    return {
        "authoritative": True,
        "persisted": True,
        "tenant_id": _TENANT,
        "command_id": "cmd-1",
        "receipt_id": "rcpt-1",
    } | overrides


def _require(client, result):
    client.require_authoritative_response(
        result,
        tenant_id=_TENANT,
        required=("receipt_id",),
        proof_name="probe",
        command_id="cmd-1",
    )


def _request(client, result):
    client.require_authoritative_response(
        result,
        tenant_id=_TENANT,
        required=("receipt_id",),
        proof_name="execution request",
        command_id="cmd-1",
        requested_by="user-b",
    )


def test_a_colleagues_earlier_request_is_a_conflict_not_an_outage(client):
    """The record is proven and is this very request; only its author is another person."""
    _request(client, _proof(requested_by="user-b"))
    with pytest.raises(HTTPException) as exc:
        _request(client, _proof(requested_by="user-a", replay=True))
    assert exc.value.status_code == 409
    assert "another user" in exc.value.detail
    assert "user-a" not in exc.value.detail


@pytest.mark.parametrize(
    "overrides",
    [
        {"requested_by": None},
        {"requested_by": ""},
        {"requested_by": "user-a", "replay": False},
        {"requested_by": "user-a", "replay": None},
        {"requested_by": "user-a", "replay": 1},
        {"requested_by": "user-a", "command_id": "cmd-2"},
        {"requested_by": "user-a", "tenant_id": "someone-else"},
        {"requested_by": "user-a", "persisted": False},
        {"requested_by": "user-a", "authoritative": 1},
        {"requested_by": "user-a", "receipt_id": ""},
        {"requested_by": "user-b", "command_id": "cmd-2"},
    ],
)
def test_anything_else_unproven_stays_an_outage(client, overrides):
    with pytest.raises(HTTPException) as exc:
        _request(client, _proof(**{"replay": True} | overrides))
    assert exc.value.status_code == 503


def test_a_complete_proof_is_accepted(client):
    _require(client, _proof())


@pytest.mark.parametrize(
    "overrides",
    [
        {"authoritative": False},
        {"authoritative": "true"},
        {"authoritative": 1},
        {"authoritative": None},
        {"persisted": False},
        {"persisted": "yes"},
        {"persisted": 1},
        {"persisted": None},
    ],
)
def test_authoritative_and_persisted_must_be_literally_true(client, overrides):
    with pytest.raises(HTTPException) as exc:
        _require(client, _proof(**overrides))
    assert exc.value.status_code == 503


@pytest.mark.parametrize("missing", ["authoritative", "persisted"])
def test_a_proof_without_the_flags_is_refused(client, missing):
    result = _proof()
    result.pop(missing)
    with pytest.raises(HTTPException) as exc:
        _require(client, result)
    assert exc.value.status_code == 503


def test_revoking_a_refresh_token_without_a_backend_raises():
    session_tokens = _load("session_tokens", "services/auth/session_tokens.py")
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(session_tokens.revoke_refresh(None, "refresh-token"))


def test_a_refresh_token_is_deleted_from_the_backend():
    session_tokens = _load("session_tokens", "services/auth/session_tokens.py")
    deleted = []

    class Backend:
        async def delete(self, key):
            deleted.append(key)

    asyncio.run(session_tokens.revoke_refresh(Backend(), "refresh-token"))
    assert deleted == ["sahool:refresh:refresh-token"]


@pytest.mark.parametrize("kind", ["activation", "rollback"])
def test_a_registry_claim_names_its_tenant(kind):
    persistence = _load("decision_persistence", "services/decision-service/persistence.py")
    row = {
        "tenant_id": _TENANT,
        f"{kind}_claim_id": "claim-1",
        f"{kind}_command_id": "cmd-1",
        "adapter_id": "adapter-1",
    }
    claim = persistence._authoritative_registry_claim(row, kind=kind, replay=True)
    assert claim["tenant_id"] == _TENANT
    assert claim["authoritative"] is True and claim["persisted"] is True
    assert claim[f"{kind}_command_id"] == "cmd-1" and claim["replay"] is True


# Lab receipt 1772-v3: the phase10 cycle overrode a computed "promote" to "blocked" after the
# promotion id was derived, so a temporally blocked cycle and a later safe cycle on the same
# pair shared one id and the safe promote never moved the alias.


def _models():
    champion = {
        "model_id": "m-champion",
        "task": "agronomic_recommendation",
        "metrics": {"score": 0.5},
        "artifact_hash": "a" * 64,
    }
    challenger = champion | {"model_id": "m-challenger", "metrics": {"score": 0.9}}
    return champion, challenger


def test_an_external_block_decides_before_the_id_is_derived():
    from shared.mlops.runtime import apply_model_promotion

    champion, challenger = _models()
    common = {"alias": "a:production", "champion": champion, "challenger": challenger}
    promoted = apply_model_promotion(**common)
    blocked = apply_model_promotion(**common, blocked_by=("temporal_integrity_unverified",))

    assert promoted["decision"] == "promote"
    assert blocked["decision"] == "blocked"
    assert blocked["reasons"] == ["temporal_integrity_unverified"]
    assert blocked["target_model_id"] == "m-champion"
    assert blocked["promotion_id"] != promoted["promotion_id"]
    # Same pair and policy: the same pre-decision identity.
    assert blocked["legacy_promotion_id"] == promoted["legacy_promotion_id"]


def test_an_external_block_replaces_the_policy_reasons():
    """Lab 1772-v4, mutant N8: appending `blocked_by` to the policy's own failures instead of
    replacing them went unnoticed. A challenger that also fails the metric policy is blocked
    for the external reason alone."""
    from shared.mlops.runtime import apply_model_promotion

    champion, challenger = _models()
    weak = challenger | {"metrics": {"score": 0.5}}
    policy_only = apply_model_promotion(alias="a:production", champion=champion, challenger=weak)
    assert policy_only["decision"] == "blocked"
    assert policy_only["reasons"] == ["insufficient_metric_improvement"]

    blocked = apply_model_promotion(
        alias="a:production",
        champion=champion,
        challenger=weak,
        blocked_by=("temporal_integrity_unverified",),
    )
    assert blocked["decision"] == "blocked"
    assert blocked["reasons"] == ["temporal_integrity_unverified"]


def test_the_legacy_id_is_the_id_the_previous_code_derived():
    import hashlib
    import json

    from shared.mlops.runtime import apply_model_promotion

    champion, challenger = _models()
    policy = {"primary_metric": "score", "min_improvement": 0.02, "require_artifact_hash": True}
    result = apply_model_promotion(
        alias="a:production", champion=champion, challenger=challenger, policy=policy
    )
    previous = {
        "alias": "a:production",
        "champion": "m-champion",
        "challenger": "m-challenger",
        "policy": policy,
    }
    raw = json.dumps(previous, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    assert result["legacy_promotion_id"] == f"prom_{hashlib.sha256(raw).hexdigest()[:14]}"
    assert result["promotion_id"] != result["legacy_promotion_id"]


def _cycle(temporally_safe: bool):
    from shared.continuous_learning_phase10 import run_phase10_learning_cycle

    records = [
        {
            "feature_id": f"f-{i}",
            "entity_type": "field",
            "entity_id": "fld",
            "tenant_id": _TENANT,
            "source_version": "v1",
            "event_time": f"2026-06-26T{i:02d}:00:00+03:00",
            "available_at": f"2026-06-26T{i:02d}:01:00+03:00",
            "ingested_at": f"2026-06-26T{i:02d}:02:00+03:00",
            "prediction_at": f"2026-06-26T{i:02d}:03:00+03:00",
            "features": {"ndvi": 0.5, "etc_mm": 5 + i},
            "labels": {"net_benefit": 10 + i},
        }
        for i in range(12)
    ]
    if not temporally_safe:
        records[0]["available_at"] = "2026-06-26T05:00:00+03:00"
    champion, challenger = _models()
    for model, uri in ((champion, "champion"), (challenger, "challenger")):
        model.pop("artifact_hash")
        model.update(name="yield", version=uri, artifacts={"uri": f"minio://fixture/{uri}"})
    return run_phase10_learning_cycle(
        phase9_cycle={"cycle_id": "c", "feature_store_batch": records},
        champion_model=champion,
        challenger_model=challenger,
    )["model_registry_runtime"]


def test_a_temporally_blocked_cycle_and_a_safe_cycle_have_different_promotion_ids():
    blocked = _cycle(temporally_safe=False)
    promoted = _cycle(temporally_safe=True)
    b, p = blocked["serving_promotion"], promoted["serving_promotion"]

    assert b["decision"] == "blocked" and b["reasons"] == ["temporal_integrity_unverified"]
    assert p["decision"] == "promote"
    assert b["promotion_id"] != p["promotion_id"]
    assert b["target_model_id"] == b["previous_model_id"]
    assert blocked["rollback_plan"] is None
