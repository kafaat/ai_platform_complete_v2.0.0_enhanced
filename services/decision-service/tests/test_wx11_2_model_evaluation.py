from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MAIN = (ROOT / "services/decision-service/main.py").read_text()
PERSIST = (ROOT / "services/decision-service/persistence.py").read_text()
ROUTER = (ROOT / "services/sahool-platform/api/routers/decision_review.py").read_text()
MIG = (ROOT / "services/decision-service/migrations/009_model_evaluation_run.sql").read_text()


def test_wx11_2_contract_present():
    assert '@app.post("/v1/learning/evaluation-runs")' in MAIN
    assert "MODEL_EVALUATION_RUN_CREATED" in PERSIST
    assert "/api/v1/learning/evaluation-runs" in ROUTER
    assert "decision_model_evaluation_runs" in MIG


def test_wx11_2_is_evaluation_only():
    segment = MAIN[MAIN.index("class ModelEvaluationRunIn") :]
    for token in ("model.fit(", "optimizer.step(", "promote_model", "mqtt.publish("):
        assert token not in segment


def test_wx11_2_append_only_and_idempotent():
    assert "append-only" in MIG
    assert "uq_model_eval_idempotency" in MIG
    assert "candidate_artifact_digest" in MIG
    assert "dataset_fingerprint_mismatch" in PERSIST
    assert "_calibration_fingerprint" in PERSIST


# ── field/season holdout is part of the evaluation evidence ─────────────────────────────
# A promotion decision is computed from the run's metrics alone; the holdout contract ran
# only in a QA preflight script, so a run with no independent fields/seasons could be promoted.

_HOLDOUT = {
    "tested_independent_fields": 2,
    "tested_independent_seasons": 2,
    "dataset_frozen_at": "2026-01-01T00:00:00+00:00",
    "evaluation_completed_at": "2026-01-02T00:00:00+00:00",
}


def _client():
    import importlib.util
    import sys

    from fastapi.testclient import TestClient

    service_dir = ROOT / "services/decision-service"
    if str(service_dir) not in sys.path:
        sys.path.insert(0, str(service_dir))
    spec = importlib.util.spec_from_file_location("decision_wx11_2_main", service_dir / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return TestClient(mod.app, raise_server_exceptions=False)


def _body(metadata):
    return {
        "model_id": "m",
        "dataset_fingerprint": "a" * 64,
        "dataset_count": 3,
        "evaluator_version": "ev1",
        "baseline_metrics": {"rmse": 10.0},
        "candidate_metrics": {"rmse": 9.0},
        "candidate_artifact_uri": "s3://m",
        "candidate_artifact_digest": "b" * 64,
        "artifact_format": "onnx",
        "idempotency_key": "idem-1",
        "metadata": metadata,
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ({}, "insufficient_field_holdout"),
        ({"holdout": {**_HOLDOUT, "tested_independent_seasons": 1}}, "insufficient_season_holdout"),
        (
            {"holdout": {**_HOLDOUT, "evaluation_completed_at": "2025-12-31T00:00:00+00:00"}},
            "dataset_freeze_or_evaluation_timestamp_invalid",
        ),
    ],
)
def test_an_evaluation_run_without_holdout_evidence_is_refused(monkeypatch, metadata, reason):
    r = _client().post(
        "/v1/learning/evaluation-runs",
        json=_body(metadata),
        headers={"X-Tenant-Id": "00000000-0000-0000-0000-000000001102", "X-Evaluated-By": "e"},
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "HOLDOUT_EVIDENCE_REQUIRED" and reason in detail["reasons"]


@pytest.mark.unit
def test_an_evaluation_run_with_holdout_evidence_passes_the_check(monkeypatch):
    """With the holdout present the request reaches the system-of-record gate (503 here, no
    database) instead of the 422 holdout refusal."""
    monkeypatch.delenv("DECISION_SERVICE_SOR_ENABLED", raising=False)
    r = _client().post(
        "/v1/learning/evaluation-runs",
        json=_body({"holdout": _HOLDOUT}),
        headers={"X-Tenant-Id": "00000000-0000-0000-0000-000000001102", "X-Evaluated-By": "e"},
    )
    assert r.status_code == 503, r.text
