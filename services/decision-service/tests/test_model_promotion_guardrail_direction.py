"""Behavioural tests for create_model_promotion_decision guardrail direction.

Guardrail metrics must be judged in their own direction: for an error metric (mae, rmse, ...)
a larger candidate value is a regression, not an improvement. The primary-metric threshold
must also be non-negative so a policy cannot declare a worse model eligible. These tests run
the persistence function against an in-memory fake connection (no Postgres).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import persistence  # noqa: E402

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000001103"


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, baseline: dict, candidate: dict):
        self.baseline = baseline
        self.candidate = candidate
        self.inserted: tuple | None = None

    def transaction(self):
        return _Tx()

    async def execute(self, *args):
        return None

    async def fetchrow(self, sql, *args):
        if "FROM decision_model_promotion_decisions" in sql:
            return None
        if "FROM decision_model_evaluation_runs" in sql:
            return {
                "baseline_metrics": self.baseline,
                "candidate_metrics": self.candidate,
                "model_id": "m",
                "feature_set_id": None,
                "candidate_artifact_uri": "u",
                "candidate_artifact_digest": "d" * 64,
                "agronomic_cohorts": {},
                "agronomic_cohort_fingerprint": "f",
            }
        if "INSERT INTO decision_model_promotion_decisions" in sql:
            self.inserted = args
            return {
                "promotion_decision_id": args[0],
                "evaluation_run_id": args[2],
                "model_id": "m",
                "feature_set_id": None,
                "policy_version": args[5],
                "policy_snapshot": json.loads(args[6]),
                "metric_deltas": json.loads(args[7]),
                "decision_state": args[8],
                "decision_reason": args[9],
                "candidate_artifact_uri": "u",
                "candidate_artifact_digest": "d" * 64,
                "agronomic_cohorts": {},
                "agronomic_cohort_fingerprint": "f",
                "decided_by": "x",
                "decided_at": "t",
            }
        raise AssertionError(f"unexpected query: {sql}")

    async def close(self):
        return None


def _payload(**overrides) -> SimpleNamespace:
    base = {
        "evaluation_run_id": "eval_1",
        "policy_version": "v1",
        "primary_metric": "rmse",
        "min_improvement": 0.5,
        "lower_is_better": True,
        "max_regression": 0.0,
        "guardrail_metrics": ["mae"],
        "idempotency_key": "idem_1",
        "metadata": {},
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _decide(monkeypatch, conn: _FakeConn, payload: SimpleNamespace) -> dict:
    async def fake_connect():
        return conn

    import model_governance

    # These unit cases isolate metric direction (including internal explicit specs).
    # The live PG16 writer test loads and verifies a real, tenant-scoped owner catalog.
    approved = {k: getattr(payload, k) for k in model_governance.Policy.model_fields}
    owner = SimpleNamespace(
        matches=lambda run: (
            run["baseline_metrics"] == conn.baseline and run["candidate_metrics"] == conn.candidate
        ),
        policy=SimpleNamespace(model_dump=lambda: approved),
        fingerprint=lambda: "a" * 64,
    )
    monkeypatch.setattr(
        model_governance,
        "owner_release",
        lambda tenant, model, features: (
            owner if (tenant, model, features) == (TENANT, "m", None) else None
        ),
    )
    monkeypatch.setattr(persistence, "_connect", fake_connect)
    return asyncio.run(
        persistence.create_model_promotion_decision(
            tenant_id=TENANT, decided_by="x", payload=payload
        )
    )


def test_error_guardrail_getting_worse_is_a_regression(monkeypatch):
    # Primary rmse improves 10 -> 9, but guardrail mae degrades 2 -> 9.
    conn = _FakeConn({"rmse": 10.0, "mae": 2.0}, {"rmse": 9.0, "mae": 9.0})
    result = _decide(monkeypatch, conn, _payload())
    assert result["decision_state"] == "promotion_rejected"
    assert result["decision_reason"] == "guardrail_regression"
    assert result["metric_deltas"]["mae"] == pytest.approx(-7.0)
    assert result["policy_snapshot"]["failed_guardrails"] == ["mae"]


def test_error_guardrail_improving_is_not_a_regression(monkeypatch):
    conn = _FakeConn({"rmse": 10.0, "mae": 2.0}, {"rmse": 9.0, "mae": 1.5})
    result = _decide(monkeypatch, conn, _payload())
    assert result["decision_state"] == "promotion_eligible"
    assert result["metric_deltas"]["mae"] == pytest.approx(0.5)


def test_higher_is_better_guardrail_keeps_its_direction(monkeypatch):
    conn = _FakeConn({"rmse": 10.0, "accuracy": 0.9}, {"rmse": 9.0, "accuracy": 0.8})
    result = _decide(monkeypatch, conn, _payload(guardrail_metrics=["accuracy"]))
    assert result["decision_state"] == "promotion_rejected"
    assert result["metric_deltas"]["accuracy"] == pytest.approx(-0.1)


def test_explicit_guardrail_spec_sets_direction(monkeypatch):
    # "yield_gap" is not a known error-metric name; the spec says lower is better.
    conn = _FakeConn({"rmse": 10.0, "yield_gap": 1.0}, {"rmse": 9.0, "yield_gap": 3.0})
    spec = [{"metric": "yield_gap", "lower_is_better": True}]
    result = _decide(monkeypatch, conn, _payload(guardrail_metrics=spec))
    assert result["decision_state"] == "promotion_rejected"
    assert result["metric_deltas"]["yield_gap"] == pytest.approx(-2.0)
    assert result["policy_snapshot"]["guardrail_directions"] == {"yield_gap": True}


def test_negative_min_improvement_is_refused(monkeypatch):
    conn = _FakeConn({"rmse": 10.0, "mae": 2.0}, {"rmse": 11.0, "mae": 2.0})
    result = _decide(monkeypatch, conn, _payload(min_improvement=-5.0, guardrail_metrics=[]))
    assert result == {"status": "conflict", "reason": "min_improvement_must_be_non_negative"}
    assert conn.inserted is None


@pytest.mark.parametrize(
    "spec",
    [
        [{"metric": "mae", "lower_is_better": "yes"}],
        [{"lower_is_better": True}],
        ["mae", {"metric": "mae", "lower_is_better": False}],
    ],
)
def test_malformed_or_contradictory_guardrail_specs_are_refused(monkeypatch, spec):
    conn = _FakeConn({"rmse": 10.0, "mae": 2.0}, {"rmse": 9.0, "mae": 2.0})
    result = _decide(monkeypatch, conn, _payload(guardrail_metrics=spec))
    assert result == {"status": "conflict", "reason": "guardrail_metrics_invalid"}
    assert conn.inserted is None


def test_plain_name_request_hash_is_unchanged():
    payload = _payload(guardrail_metrics=["mae", "accuracy", "mae"])
    legacy = hashlib.sha256(
        json.dumps(
            {
                "evaluation_run_id": payload.evaluation_run_id,
                "policy_version": payload.policy_version,
                "primary_metric": payload.primary_metric,
                "min_improvement": payload.min_improvement,
                "lower_is_better": payload.lower_is_better,
                "max_regression": payload.max_regression,
                "guardrail_metrics": sorted(set(payload.guardrail_metrics)),
                "metadata": payload.metadata,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()
    assert persistence._promotion_decision_hash(payload) == legacy


# ── the owner's release file: read as written, or not at all ──────────────────────────────

_RELEASE = {
    "owner_reference": "owner",
    "feature_set_id": "fs-1",
    "evaluation": {
        "dataset_fingerprint": "d" * 64,
        "dataset_count": 40,
        "evaluator_version": "v1",
        "baseline_metrics": {"mae": 2.0},
        "candidate_metrics": {"mae": 1.0},
        "candidate_artifact_uri": "memory://candidate",
        "candidate_artifact_digest": "a" * 64,
        "artifact_format": "onnx",
    },
    "holdout": {
        "tested_independent_fields": 2,
        "tested_independent_seasons": 2,
        "dataset_frozen_at": "2026-01-01T00:00:00Z",
        "evaluation_completed_at": "2026-01-02T00:00:00Z",
    },
    "policy": {
        "policy_version": "p1",
        "primary_metric": "mae",
        "min_improvement": 0.1,
        "max_regression": 0.0,
        "lower_is_better": True,
        "guardrail_metrics": [],
    },
    "target_environment": "staging",
    "registry_alias": "champion",
    "previous_artifact_uri": "memory://previous",
    "previous_artifact_digest": "b" * 64,
}


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = tmp_path / "releases.json"
    monkeypatch.setenv("DECISION_MODEL_RELEASES_FILE", str(path))

    def write(part=None, **changed):
        release = {**_RELEASE, part: {**_RELEASE[part], **changed}} if part else _RELEASE | changed
        path.write_text(json.dumps({TENANT: {"m": release}}), encoding="utf-8")
        path.chmod(0o640)
        return path

    write()
    return write


def _release(tenant=TENANT, model="m", features="fs-1"):
    import model_governance

    return model_governance.owner_release(tenant, model, features)


def test_a_release_answers_for_its_own_tenant_model_and_features(catalog):
    assert _release().registry_alias == "champion"
    assert _release(tenant="other") is _release(model="other") is _release(features="fs-2") is None


@pytest.mark.parametrize("mode", [0o660, 0o606])
def test_a_release_file_others_may_write_is_not_read(catalog, mode):
    catalog().chmod(mode)
    assert _release() is None


def test_a_link_in_place_of_the_release_file_is_not_followed(catalog, monkeypatch):
    path = catalog()
    link = path.with_name("link.json")
    link.symlink_to(path)
    monkeypatch.setenv("DECISION_MODEL_RELEASES_FILE", str(link))
    assert _release() is None


@pytest.mark.parametrize(
    ("part", "changed"),
    [
        ("holdout", {"tested_independent_fields": 0}),
        ("holdout", {"evaluation_completed_at": "2025-01-01T00:00:00Z"}),
        ("evaluation", {"candidate_artifact_uri": "https://x.example/m?sig=1"}),
        (None, {"previous_artifact_uri": "https://user@x.example/m"}),
        (None, {"previous_artifact_uri": "https://x.example/m#part"}),
        # Withdrawing the new model would bring the same model back.
        (None, {"previous_artifact_digest": "a" * 64}),
    ],
)
def test_an_unsafe_release_is_refused(catalog, part, changed):
    catalog(part, **changed)
    assert _release() is None


@pytest.mark.parametrize("changed", [None, "holdout", "dataset", "missing"])
def test_an_approval_stands_only_on_the_run_the_owner_released(catalog, changed):
    import model_governance

    release = _release()
    run = release.evaluation.model_dump() | {"metadata": json.dumps({"holdout": release.holdout})}
    if changed == "holdout":
        run["metadata"] = json.dumps(
            {"holdout": {**release.holdout, "tested_independent_fields": 1}}
        )
    elif changed == "dataset":
        run["dataset_count"] = 39

    class Runs:
        async def fetchrow(self, *_args):
            return None if changed == "missing" else run

    promotion = {
        "model_id": "m",
        "feature_set_id": "fs-1",
        "policy_version": "p1",
        "evaluation_run_id": "run",
        "policy_snapshot": json.dumps(
            release.policy.model_dump(exclude={"policy_version"})
            | {"release_fingerprint": release.fingerprint()}
        ),
    }
    stands = asyncio.run(model_governance.approved_release(Runs(), TENANT, promotion))
    assert (stands is not None) is (changed is None)
