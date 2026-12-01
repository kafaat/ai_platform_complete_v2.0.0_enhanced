"""Model serving decisions. The migrated database suite covers persistence, retry and aliases."""

import pytest

from shared.runtime_worker_contracts import build_model_promotion_action, env_bool

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("decision", "enabled", "backend", "uri", "reason", "action"),
    [
        ("promote", None, "configured", "artifact", "model_serving_disabled", "block"),
        ("promote", "true", None, "artifact", "model_serving_backend_url_missing", "block"),
        ("promote", "true", "configured", None, "artifact_metadata_missing", "block"),
        ("rejected", "true", "configured", "artifact", "decision_rejected", "skip"),
        ("promote", "true", "configured", "artifact", None, "request_serving_promotion"),
    ],
)
def test_model_promotion_decision(monkeypatch, decision, enabled, backend, uri, reason, action):
    if enabled is None:
        monkeypatch.delenv("MODEL_SERVING_ENABLED", raising=False)
    else:
        monkeypatch.setenv("MODEL_SERVING_ENABLED", enabled)
    result = build_model_promotion_action(
        decision=decision,
        target_model_id="m2",
        artifact_uri=uri,
        artifact_hash="abc",
        serving_enabled=env_bool("MODEL_SERVING_ENABLED"),
        serving_backend_url=backend,
    )
    assert (result["action"], result["reason"]) == (action, reason)
    assert result["physical_effect"] is False
    if action == "request_serving_promotion":
        assert result["status"] == "queued"
        assert result["receipt"] == {"target_model_id": "m2"}
    else:
        assert result["status"] == "blocked"
