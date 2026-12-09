"""Helm: a multi-replica ai-agronomist must share its approval/audit store.

``services/ai_agronomist/agent_stores.py`` keeps approvals in process memory unless
``SAHOOL_AGENT_STORE_BACKEND=redis`` and a Redis URL are set. The chart ran two replicas with
neither, so a pending approval created on one pod was invisible to the other and lost on restart.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "helm" / "sahool"


def _values(name: str) -> dict:
    return yaml.safe_load((CHART / name).read_text(encoding="utf-8")) or {}


def _agronomist(values: dict) -> dict:
    return (values.get("services") or values.get("workloads") or {}).get("sahool-ai-agronomist", {})


@pytest.mark.parametrize(
    "overlay", ["values.yaml", "values-production.yaml", "values-staging.yaml"]
)
def test_more_than_one_replica_uses_the_shared_redis_store(overlay):
    base = _values("values.yaml")
    svc = {**_agronomist(base), **_agronomist(_values(overlay))}
    assert svc, "sahool-ai-agronomist missing from the chart"
    if int(svc.get("replicas", 1)) > 1:
        base_svc = _agronomist(base)
        assert base_svc["env"].get("SAHOOL_AGENT_STORE_BACKEND") == "redis"
        secret_key = base_svc["secretEnv"].get("SAHOOL_AGENT_REDIS_URL")
        assert secret_key, "the Redis URL must come from a secret, not a literal"
        assert secret_key in base["global"]["secretRefs"]


def test_the_store_reads_the_variable_the_chart_sets():
    src = (ROOT / "services" / "ai_agronomist" / "agent_stores.py").read_text(encoding="utf-8")
    assert '"SAHOOL_AGENT_STORE_BACKEND"' in src
    assert '"SAHOOL_AGENT_REDIS_URL"' in src


def test_platform_and_advisor_reference_the_same_assertion_secrets():
    base = _values("values.yaml")
    refs = base["global"]["secretRefs"]
    advisor = _agronomist(base)
    platform = base["workloads"]["sahool-platform"]
    names = ("PLATFORM_TENANT_ASSERTION_KEY", "PLATFORM_TENANT_ASSERTION_KEY_ID")
    for name in names:
        signer = advisor["secretEnv"].get(name)
        assert signer and refs.get(signer), name
        assert platform["secretEnv"].get(name) == signer
        assert name not in advisor["env"] and name not in platform["env"]
    assert refs[advisor["secretEnv"][names[0]]] != refs[advisor["secretEnv"][names[1]]]


def test_platform_has_a_dedicated_assertion_replay_store_secret():
    values = _values("values.yaml")
    refs = values["global"]["secretRefs"]
    name = "PLATFORM_TENANT_ASSERTION_REDIS_URL"
    env = values["workloads"]["sahool-platform"]["secretEnv"]
    replay_ref = env[name]
    assert replay_ref != env["REDIS_URL"]
    assert list(env.values()).count(replay_ref) == 1
    assert refs[replay_ref] and list(refs.values()).count(refs[replay_ref]) == 1


def test_only_the_platform_receives_the_assertion_replay_store_url():
    """Lab 1790-v1 V3: the replay store belongs to the platform; no other workload,
    the advisor included, may receive its URL in any overlay."""
    name = "PLATFORM_TENANT_ASSERTION_REDIS_URL"
    for overlay in ("values.yaml", "values-staging.yaml", "values-production.yaml"):
        values = _values(overlay) or {}
        for workload, spec in (values.get("workloads") or {}).items():
            if workload == "sahool-platform" or not isinstance(spec, dict):
                continue
            assert name not in (spec.get("secretEnv") or {}), (overlay, workload)
            assert name not in (spec.get("env") or {}), (overlay, workload)
