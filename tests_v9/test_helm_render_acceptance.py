"""Helm render acceptance: lint and template for both overlays, with a pinned binary in CI.

Until this file, the chart's render tests ran on whatever helm the GitHub runner image ships
(unpinned, unverified), only the production overlay was ever rendered, nothing ran
`helm lint`, and a runner without helm would have skipped every render test green.

The CI helm-readiness job now installs helm v3.16.4 from get.helm.sh, checks its sha256 before
unpacking, and runs every ``helm_render`` test with HELM_RENDER_REQUIRED=1, where a missing
binary is a failure rather than a skip. The last test proves that switch locally, without helm.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "helm" / "sahool"
OVERLAYS = ("values-staging.yaml", "values-production.yaml")

# Read before the binary lookup: the CI helm-render step sets HELM_RENDER_REQUIRED=1, so a
# missing helm fails these tests there instead of skipping them green.
HELM_RENDER_REQUIRED = os.environ.get("HELM_RENDER_REQUIRED") == "1"


def needs_helm(test):
    skip = pytest.mark.skipif(
        not HELM_RENDER_REQUIRED and shutil.which("helm") is None,
        reason="helm binary not installed",
    )
    return pytest.mark.helm_render(skip(test))


def _deep_merge(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _values(overlay: str) -> dict:
    base = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    extra = yaml.safe_load((CHART / overlay).read_text(encoding="utf-8")) or {}
    return _deep_merge(base, extra)


def _helm(command: str, overlay: str, *extra: str) -> subprocess.CompletedProcess:
    args = ["helm", command]
    if command == "template":
        args.append("sahool")
    args += [str(CHART), "-f", str(CHART / "values.yaml"), "-f", str(CHART / overlay)]
    args += extra
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", check=False)


def _render(overlay: str) -> list[dict]:
    result = _helm("template", overlay)
    assert result.returncode == 0, f"helm template with {overlay} failed:\n{result.stderr}"
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _by_kind(docs: list[dict], kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in docs if d.get("kind") == kind}


@needs_helm
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_helm_lint_passes_for_the_overlay(overlay: str) -> None:
    result = _helm("lint", overlay)
    assert result.returncode == 0, f"helm lint with {overlay}:\n{result.stdout}\n{result.stderr}"
    assert "0 chart(s) failed" in result.stdout, result.stdout


@needs_helm
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_every_enabled_workload_renders_its_deployment_and_service(overlay: str) -> None:
    values = _values(overlay)
    docs = _render(overlay)
    deployments = _by_kind(docs, "Deployment")
    services = _by_kind(docs, "Service")
    enabled = {n: s for n, s in values["workloads"].items() if s.get("enabled")}
    assert enabled, f"{overlay}: no enabled workload"
    assert set(enabled) <= set(deployments), sorted(set(enabled) - set(deployments))
    assert set(deployments) - set(enabled) <= {"sahool-gateway"}, sorted(deployments)
    for name, spec in enabled.items():
        deployment = deployments[name]["spec"]
        assert deployment["replicas"] == spec["replicas"], (overlay, name)
        container = deployment["template"]["spec"]["containers"][0]
        assert container["image"] == spec["image"], (overlay, name, container["image"])
        ports = services[name]["spec"]["ports"]
        assert [p["port"] for p in ports] == [spec["port"]], (overlay, name, ports)


@needs_helm
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_rendered_advisor_and_platform_share_assertion_key_and_id(overlay: str) -> None:
    values = _values(overlay)
    deployments = _by_kind(_render(overlay), "Deployment")
    for workload in ("sahool-ai-agronomist", "sahool-platform"):
        env = deployments[workload]["spec"]["template"]["spec"]["containers"][0]["env"]
        for name, ref in (
            ("PLATFORM_TENANT_ASSERTION_KEY", "platformTenantAssertionKey"),
            ("PLATFORM_TENANT_ASSERTION_KEY_ID", "platformTenantAssertionKeyId"),
        ):
            secret = {"name": values["global"]["secretRefs"][ref], "key": "value"}
            assert [entry for entry in env if entry["name"] == name] == [
                {"name": name, "valueFrom": {"secretKeyRef": secret}}
            ]


# One owner switch for the two services that enforce it: (variable, global value, the second one).
SWITCHES = [
    ("SAHOOL_SPECIALTY_ENFORCE", "specialtyEnforce", "sahool-decision-service"),
    ("SAHOOL_FARM_SCOPE_ENFORCE", "farmScopeEnforce", "sahool-field-management"),
]


@needs_helm
@pytest.mark.parametrize("value", ["false", "true"])
@pytest.mark.parametrize(("name", "key", "second"), SWITCHES, ids=[s[1] for s in SWITCHES])
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_one_switch_renders_into_both_services(overlay: str, name, key, second, value) -> None:
    args = () if value == "false" else ("--set", f"global.{key}=true")  # off is the default
    result = _helm("template", overlay, *args)
    assert result.returncode == 0, result.stderr
    rendered: dict[str, list[str]] = {}
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    for workload, deployment in _by_kind(docs, "Deployment").items():
        for entry in deployment["spec"]["template"]["spec"]["containers"][0].get("env", []):
            if entry["name"] == name:
                rendered.setdefault(workload, []).append(entry["value"])
    assert rendered == {"sahool-platform": [value], second: [value]}


@needs_helm
@pytest.mark.parametrize(("name", "key", "second"), SWITCHES, ids=[s[1] for s in SWITCHES])
def test_a_service_cannot_set_the_switch_alone(name, key, second) -> None:
    result = _helm("template", OVERLAYS[0], "--set-string", f"workloads.{second}.env.{name}=1")
    assert result.returncode != 0 and f"global.{key}" in result.stderr


@needs_helm
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_only_platform_renders_the_assertion_replay_store(overlay: str) -> None:
    name = "PLATFORM_TENANT_ASSERTION_REDIS_URL"
    ref = _values(overlay)["global"]["secretRefs"]["platformTenantAssertionRedisUrl"]
    consumers = []
    for workload, deployment in _by_kind(_render(overlay), "Deployment").items():
        for container in deployment["spec"]["template"]["spec"]["containers"]:
            for entry in container.get("env", []):
                secret = entry.get("valueFrom", {}).get("secretKeyRef", {})
                if entry["name"] == name or secret.get("name") == ref:
                    consumers.append((workload, entry))
    expected = {"name": name, "valueFrom": {"secretKeyRef": {"name": ref, "key": "value"}}}
    assert consumers == [("sahool-platform", expected)]


# Each receiver of a signed tenant, and the values key of its previous assertion key.
PREVIOUS_KEYS = {
    "sahool-platform": ("PLATFORM", "platformTenantAssertionPreviousKey"),
    "sahool-field-management": ("FIELD_SERVICE", "fieldServiceTenantAssertionPreviousKey"),
    "sahool-knowledge-graph": ("KNOWLEDGE_GRAPH", "knowledgeGraphTenantAssertionPreviousKey"),
    "sahool-rag-retrieval": ("RAG_RETRIEVAL", "ragRetrievalTenantAssertionPreviousKey"),
}


def _previous_key_env(*args: str, overlay: str) -> dict[str, dict[str, dict]]:
    """``{workload: {variable: its entry}}`` of every ``*_PREVIOUS_KEY[_ID]`` the chart renders."""
    result = _helm("template", overlay, *args)
    assert result.returncode == 0, result.stderr
    found: dict[str, dict[str, dict]] = {}
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    for workload, deployment in _by_kind(docs, "Deployment").items():
        for entry in deployment["spec"]["template"]["spec"]["containers"][0].get("env", []):
            if "_PREVIOUS_KEY" in entry["name"]:
                found.setdefault(workload, {})[entry["name"]] = entry
    return found


@needs_helm
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_a_previous_assertion_key_renders_only_while_its_secret_is_named(overlay: str) -> None:
    ids = {
        workload: {f"{prefix}_TENANT_ASSERTION_PREVIOUS_KEY_ID": "previous"}
        for workload, (prefix, _ref) in PREVIOUS_KEYS.items()
    }
    # By default no receiver reads a previous key, and no Secret for one is needed.
    default = _previous_key_env(overlay=overlay)
    assert {w: {n: e["value"] for n, e in env.items()} for w, env in default.items()} == ids

    args = []
    for _prefix, ref in PREVIOUS_KEYS.values():
        args += ["--set", f"global.optionalSecretRefs.{ref}=old-{ref.lower()}"]
    rotating = _previous_key_env(*args, overlay=overlay)
    for workload, (prefix, ref) in PREVIOUS_KEYS.items():
        name = f"{prefix}_TENANT_ASSERTION_PREVIOUS_KEY"
        secret = {"name": f"old-{ref.lower()}", "key": "value"}
        assert rotating[workload].pop(name) == {"name": name, "valueFrom": {"secretKeyRef": secret}}
    assert rotating == default  # nothing else, and in no other workload


@needs_helm
def test_an_optional_secret_variable_must_name_a_known_reference() -> None:
    result = _helm(
        "template",
        OVERLAYS[0],
        "--set",
        "workloads.sahool-rag-retrieval.optionalSecretEnv.X_PREVIOUS_KEY=typo",
    )
    assert result.returncode != 0 and "global.optionalSecretRefs" in result.stderr


@needs_helm
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_the_render_carries_default_deny_and_the_required_secret_names(overlay: str) -> None:
    values = _values(overlay)
    docs = _render(overlay)
    if values.get("networkPolicy", {}).get("enabled", True):
        assert "sahool-default-deny" in _by_kind(docs, "NetworkPolicy"), overlay
    listing = _by_kind(docs, "Secret")["sahool-runtime-secrets-required"]["stringData"]
    names = listing["required-secrets"]
    for ref, name in values["global"]["secretRefs"].items():
        assert f"{name} (key: value) <- global.secretRefs.{ref}" in names, (overlay, ref)


def test_the_switch_turns_a_missing_helm_into_a_failure(tmp_path: Path) -> None:
    """With HELM_RENDER_REQUIRED=1 and no helm on PATH, a render test fails; without it, skips."""
    target = f"{Path(__file__).relative_to(ROOT)}::test_helm_lint_passes_for_the_overlay"
    base_env = {
        k: v for k, v in os.environ.items() if k not in {"HELM_RENDER_REQUIRED", "PYTEST_ADDOPTS"}
    }
    base_env.update(PATH=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist"]
    command += ["-o", "addopts=", target]

    required = subprocess.run(
        command,
        cwd=ROOT,
        env={**base_env, "HELM_RENDER_REQUIRED": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert required.returncode != 0, required.stdout
    assert "2 failed" in required.stdout and "skipped" not in required.stdout, required.stdout

    relaxed = subprocess.run(
        command, cwd=ROOT, env=base_env, capture_output=True, text=True, encoding="utf-8"
    )
    assert relaxed.returncode == 0, relaxed.stdout
    assert "2 skipped" in relaxed.stdout, relaxed.stdout
