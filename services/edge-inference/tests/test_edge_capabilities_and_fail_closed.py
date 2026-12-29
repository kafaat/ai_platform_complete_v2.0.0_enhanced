from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
EDGE = ROOT / "services" / "edge-inference"


def _load_edge(monkeypatch, *, preserve_model_env: bool = False):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-agent-token")
    # CI runner بلا صلاحيّة كتابة على /data — وجِّه sync_queue لمجلّد مؤقّت.
    import tempfile

    monkeypatch.setenv("EDGE_SYNC_DIR", tempfile.mkdtemp(prefix="edge-sync-"))
    if not preserve_model_env:
        monkeypatch.delenv("PEST_MODEL_PATH", raising=False)
        monkeypatch.delenv("YIELD_MODEL_PATH", raising=False)
        monkeypatch.setenv("MODEL_CACHE", str(EDGE / "tests" / "missing-models"))
    sys.path.insert(0, str(EDGE))
    spec = importlib.util.spec_from_file_location("edge_inference_main_test", EDGE / "main.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_capabilities_report_missing_models_without_claiming_active(monkeypatch):
    module = _load_edge(monkeypatch)
    client = TestClient(module.app)
    payload = client.get("/capabilities").json()
    assert payload["agent_token_configured"] is True
    assert payload["capabilities"]["pest_detect"]["active"] is False
    assert payload["capabilities"]["pest_detect"]["reason"] == "model_file_missing"
    assert payload["capabilities"]["yield_estimate"]["active"] is False


def test_readyz_is_degraded_when_models_are_absent(monkeypatch):
    module = _load_edge(monkeypatch)
    client = TestClient(module.app)
    response = client.get("/readyz")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["readiness_mode"] == "partial"
    assert payload["active_capability_count"] == 0
    assert payload["all_required_models_active"] is False
    assert payload["model_policy"].startswith("partial-readiness")


def test_strict_readyz_returns_503_when_models_are_absent(monkeypatch):
    monkeypatch.setenv("EDGE_READINESS_MODE", "strict")
    module = _load_edge(monkeypatch)
    client = TestClient(module.app)
    response = client.get("/readyz")
    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["readiness_mode"] == "strict"
    assert payload["model_policy"].startswith("strict-readiness")


def test_wrong_or_missing_agent_token_is_rejected(monkeypatch):
    module = _load_edge(monkeypatch)
    client = TestClient(module.app)
    response = client.post("/v1/sync/trigger", headers={"X-Agent-Token": "wrong"})
    assert response.status_code == 401


def test_strict_readyz_is_ready_when_required_model_bundles_are_loadable(monkeypatch, tmp_path):
    pest = tmp_path / "pest_detector_int8.onnx"
    yld = tmp_path / "yield_estimator_int8.onnx"
    pest.write_bytes(b"pest-model")
    yld.write_bytes(b"yield-model")
    monkeypatch.setenv("EDGE_READINESS_MODE", "strict")
    monkeypatch.setenv("PEST_MODEL_PATH", str(pest))
    monkeypatch.setenv("YIELD_MODEL_PATH", str(yld))
    # EDGE-MODEL-ARTIFACT-INTEGRITY-01: الوجودُ وحدَه لم يعد يكفي — البصمةُ المعتمدة تُفعِّل.
    monkeypatch.setenv("PEST_MODEL_SHA256", hashlib.sha256(pest.read_bytes()).hexdigest())
    monkeypatch.setenv("YIELD_MODEL_SHA256", hashlib.sha256(yld.read_bytes()).hexdigest())
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if name == "onnxruntime" else object()
    )

    module = _load_edge(monkeypatch, preserve_model_env=True)
    from models import model_bundle

    def open_session(weights, _device):
        input_shape, output_shape = (
            ([1, 3, 640, 640], [1, 14, 64]) if weights == b"pest-model" else ([1, 6], [1, 1])
        )
        return SimpleNamespace(
            get_inputs=lambda: [
                SimpleNamespace(name="input", type="tensor(float)", shape=input_shape)
            ],
            get_outputs=lambda: [
                SimpleNamespace(name="output", type="tensor(float)", shape=output_shape)
            ],
        )

    monkeypatch.setattr(model_bundle, "open_session", open_session)
    client = TestClient(module.app)
    response = client.get("/readyz")
    payload = response.json()

    assert response.status_code == 200
    assert payload["status"] == "ready"
    assert payload["readiness_mode"] == "strict"
    assert payload["all_required_models_active"] is True
    assert payload["active_capability_count"] == 2


def test_matching_digest_does_not_make_unloadable_onnx_ready(monkeypatch, tmp_path):
    pest = tmp_path / "pest_detector_int8.onnx"
    pest.write_bytes(b"not-an-onnx-model")
    yld = tmp_path / "yield_estimator_int8.onnx"
    yld.write_bytes(b"yield-model")
    monkeypatch.setenv("EDGE_READINESS_MODE", "strict")
    monkeypatch.setenv("PEST_MODEL_PATH", str(pest))
    monkeypatch.setenv("PEST_MODEL_SHA256", hashlib.sha256(pest.read_bytes()).hexdigest())
    monkeypatch.setenv("YIELD_MODEL_PATH", str(yld))
    monkeypatch.setenv("YIELD_MODEL_SHA256", hashlib.sha256(yld.read_bytes()).hexdigest())
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())

    module = _load_edge(monkeypatch, preserve_model_env=True)
    from models import model_bundle

    def open_session(weights, _device):
        if weights != b"yield-model":
            raise ValueError("unloadable model")
        return SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="input", type="tensor(float)", shape=[1, 6])],
            get_outputs=lambda: [
                SimpleNamespace(name="output", type="tensor(float)", shape=[1, 1])
            ],
        )

    monkeypatch.setattr(model_bundle, "open_session", open_session)
    client = TestClient(module.app)
    readiness = client.get("/readyz")
    capability = client.get("/capabilities").json()["capabilities"]["pest_detect"]
    assert readiness.status_code == 503
    assert readiness.json()["active_capability_count"] == 1
    assert capability["active"] is False
    assert capability["reason"] == "model_session_unavailable"
    assert readiness.json()["capabilities"]["pest_detect"] == capability


def test_production_required_forces_strict_readyz_when_models_are_absent(monkeypatch):
    monkeypatch.setenv("EDGE_READINESS_MODE", "partial")
    monkeypatch.setenv("EDGE_PRODUCTION_REQUIRED", "true")
    module = _load_edge(monkeypatch)
    client = TestClient(module.app)
    response = client.get("/readyz")
    payload = response.json()

    assert response.status_code == 503
    assert payload["status"] == "degraded"
    assert payload["readiness_mode"] == "partial"
    assert payload["production_required"] is True
    assert "EDGE_PRODUCTION_REQUIRED forces strict readiness" in payload["model_policy"]


@pytest.mark.parametrize(
    ("model_module", "model_class"),
    [("pest_detector", "EdgePestDetector"), ("yield_estimator", "EdgeYieldEstimator")],
)
def test_model_sessions_select_cuda_for_rtx_and_keep_cpu_cache_separate(
    monkeypatch, tmp_path, model_module, model_class
):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(EDGE))
    module = importlib.import_module(f"models.{model_module}")
    sessions = []

    def create_session(path, providers):
        sessions.append(providers)
        return SimpleNamespace(get_inputs=lambda: [SimpleNamespace(name="image")])

    monkeypatch.setitem(
        sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=create_session)
    )
    model_path = str(tmp_path / "demo.onnx")
    Path(model_path).touch()
    getattr(module, model_class)(model_path, "rtx5090")
    module._load_onnx_session(model_path, "rpi5")
    module._load_onnx_session(model_path, "RTX5090")
    assert sessions == [
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        ["CPUExecutionProvider"],
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
    ]


def test_readyz_identifies_its_own_image_and_rejects_another_service(monkeypatch, tmp_path):
    import json
    from functools import partial

    from shared import runtime_identity

    client = TestClient(_load_edge(monkeypatch).app)
    metadata = tmp_path / "build.json"
    stamp = {"service": "edge-inference", "git_sha": "a" * 40, "build_id": "qualification-12"}
    metadata.write_text(json.dumps(stamp), encoding="utf-8")
    load = runtime_identity.load_build_identity
    monkeypatch.setattr(
        runtime_identity, "load_build_identity", partial(load, metadata_path=metadata)
    )
    identity = client.get("/readyz").json()["runtime_identity"]
    assert identity["metadata_source"] == "immutable-image-file"
    assert {key: identity[key] for key in stamp} == stamp

    foreign = tmp_path / "foreign.json"
    foreign.write_text(json.dumps({**stamp, "service": "other"}), encoding="utf-8")
    monkeypatch.setattr(
        runtime_identity, "load_build_identity", partial(load, metadata_path=foreign)
    )
    assert client.get("/readyz").json()["runtime_identity"] is None
