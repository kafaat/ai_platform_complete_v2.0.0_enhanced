"""Plugin worker decisions for persisted sandbox policy shapes and executor configuration."""

import pytest

from shared.runtime_worker_contracts import (
    build_plugin_worker_action,
    env_bool,
    has_plugin_sandbox_policy,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("policy", "enabled", "executor", "decision", "reason"),
    [
        ('{"network":"deny"}', None, "configured", "allow", "plugin_execution_disabled"),
        ({"network": "deny"}, "true", None, "allow", "plugin_executor_url_missing"),
        ("{}", "true", "configured", "allow", "sandbox_policy_missing"),
        ("null", "true", "configured", "allow", "sandbox_policy_missing"),
        ('["deny"]', "true", "configured", "allow", "sandbox_policy_missing"),
        ({"network": "deny"}, "true", "configured", "deny", "decision_deny"),
        ('{"network":"deny"}', "true", "configured", "allow", None),
        ({"network": "deny"}, "true", "configured", "allow", None),
    ],
)
def test_plugin_decision_requires_an_allowed_sandbox_and_executor(
    monkeypatch,
    policy,
    enabled,
    executor,
    decision,
    reason,
):
    if enabled is None:
        monkeypatch.delenv("PLUGIN_EXECUTION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("PLUGIN_EXECUTION_ENABLED", enabled)
    result = build_plugin_worker_action(
        decision=decision,
        plugin_enabled=env_bool("PLUGIN_EXECUTION_ENABLED"),
        executor_url=executor,
        has_sandbox_policy=has_plugin_sandbox_policy(policy),
    )
    assert result["reason"] == reason
    if reason is None:
        assert (result["action"], result["status"]) == ("enqueue_external_executor", "queued")
        assert result["receipt"] == {"executor_url_configured": True}
    else:
        assert (result["action"], result["status"]) == ("block", "blocked")
    assert result["physical_effect"] is False
