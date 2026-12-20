"""An explicit profile must reach only canonical RAG, without changing defaults.

Helm is rendered rather than inspected as template text. The opt-in overlay is
also checked at the Compose boundary; manifest eligibility belongs to the real
RetrievalProfile tests, not to a synthetic receipt committed in deployment files.
"""

from __future__ import annotations

import json
import os
import re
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
PROFILE_ENV = {"RAG_REINDEX_PROFILE_MANIFEST", "QDRANT_COLLECTION", "EMBEDDING_MODEL"}


def _render(tmp_path: Path, overlay: str, values: dict | None = None):
    helm = shutil.which("helm")
    if not helm:
        if os.getenv("HELM_RENDER_REQUIRED") == "1":
            pytest.fail("HELM_RENDER_REQUIRED=1 but helm is unavailable")
        pytest.skip("helm binary not installed")
    overrides = tmp_path / "rag-profile-values.yaml"
    overrides.write_text(yaml.safe_dump(values or {}), encoding="utf-8")
    return subprocess.run(
        [helm, "template", "sahool", str(CHART), "-f", str(CHART / overlay), "-f", str(overrides)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _documents(result):
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _deployments(docs):
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}


def _container(deployment):
    return deployment["spec"]["template"]["spec"]["containers"][0]


def _profile(source="existingConfigMap"):
    return {
        "enabled": True,
        source: "reviewed-rag-profile",
        "key": "accepted-profile.json",
        "collection": "sahool_rag_reindex_operator_v1",
        "embeddingModel": "nomic-embed-text:latest",
    }


@pytest.mark.helm_render
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_default_chart_does_not_mount_or_select_a_retrieval_profile(tmp_path, overlay):
    docs = _documents(_render(tmp_path, overlay))
    for deployment in _deployments(docs).values():
        container = _container(deployment)
        assert "RAG_REINDEX_PROFILE_MANIFEST" not in {e["name"] for e in container.get("env", [])}
        assert not any(
            m["mountPath"].startswith("/etc/sahool/rag-profile")
            for m in container.get("volumeMounts", [])
        )


@pytest.mark.helm_render
@pytest.mark.parametrize("overlay", OVERLAYS)
@pytest.mark.parametrize(
    "source,volume_kind,name_key",
    [
        ("existingConfigMap", "configMap", "name"),
        ("existingSecret", "secret", "secretName"),
    ],
)
def test_profile_reaches_only_rag_as_a_readonly_external_file(
    tmp_path, overlay, source, volume_kind, name_key
):
    default_docs = _documents(_render(tmp_path, overlay))
    docs = _documents(_render(tmp_path, overlay, {"ragRetrievalProfile": _profile(source)}))
    deployments = _deployments(docs)
    rag = deployments.pop("sahool-rag-retrieval")
    defaults = _deployments(default_docs)
    defaults.pop("sahool-rag-retrieval")
    assert deployments == defaults, "profile options must not alter other consumers"
    # No receipt resource is generated or invented by this chart.
    assert [d for d in docs if d["kind"] != "Deployment"] == [
        d for d in default_docs if d["kind"] != "Deployment"
    ]
    env = [e for e in _container(rag)["env"] if e["name"] in PROFILE_ENV]
    assert sorted(env, key=lambda e: e["name"]) == [
        {"name": "EMBEDDING_MODEL", "value": "nomic-embed-text:latest"},
        {"name": "QDRANT_COLLECTION", "value": "sahool_rag_reindex_operator_v1"},
        {"name": "RAG_REINDEX_PROFILE_MANIFEST", "value": "/etc/sahool/rag-profile/manifest.json"},
    ]
    mounts = [
        m for m in _container(rag)["volumeMounts"] if m["mountPath"] == "/etc/sahool/rag-profile"
    ]
    assert mounts == [
        {"name": "rag-retrieval-profile", "mountPath": "/etc/sahool/rag-profile", "readOnly": True}
    ]
    volumes = rag["spec"]["template"]["spec"]["volumes"]
    volume = next(v for v in volumes if v["name"] == mounts[0]["name"])
    assert volume[volume_kind][name_key] == "reviewed-rag-profile"
    assert volume[volume_kind]["optional"] is False
    assert volume[volume_kind]["items"] == [
        {"key": "accepted-profile.json", "path": "manifest.json"}
    ]


@pytest.mark.helm_render
@pytest.mark.parametrize(
    "change",
    [
        {"existingConfigMap": ""},
        {"existingSecret": "second-source"},
        {"existingConfigMap": "INVALID/NAME"},
        {"existingConfigMap": 42},
        {"key": ""},
        {"key": "../manifest.json"},
        {"collection": ""},
        {"collection": "sahool_agri_kb"},
        {"collection": "sahool_rag_reindex_bad/name"},
        {"embeddingModel": ""},
        {"embeddingModel": "other-model:latest"},
        {"enabled": "true"},
    ],
)
def test_enabled_profile_refuses_incomplete_or_malformed_options(tmp_path, change):
    profile = _profile()
    profile.update(change)
    result = _render(tmp_path, OVERLAYS[0], {"ragRetrievalProfile": profile})
    assert result.returncode != 0, "an invalid profile must not render a runnable deployment"
    assert "ragRetrievalProfile" in result.stderr


@pytest.mark.helm_render
@pytest.mark.parametrize("section", ["env", "secretEnv"])
@pytest.mark.parametrize("name", sorted(PROFILE_ENV))
def test_profile_refuses_duplicate_environment_authority(tmp_path, section, name):
    values = {
        "ragRetrievalProfile": _profile(),
        "workloads": {"sahool-rag-retrieval": {section: {name: "conflicting-value"}}},
    }
    result = _render(tmp_path, OVERLAYS[0], values)
    assert result.returncode != 0
    assert "ragRetrievalProfile" in result.stderr
    assert name in result.stderr


@pytest.mark.helm_render
def test_profile_cannot_be_enabled_for_a_disabled_workload(tmp_path):
    result = _render(
        tmp_path,
        OVERLAYS[0],
        {
            "ragRetrievalProfile": _profile(),
            "workloads": {"sahool-rag-retrieval": {"enabled": False}},
        },
    )
    assert result.returncode != 0
    assert "ragRetrievalProfile" in result.stderr


def test_compose_profile_overlay_is_isolated_and_requires_operator_inputs():
    path = ROOT / "docker-compose.rag-profile.yml"
    assert path.is_file(), "the opt-in profile overlay is missing"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(config) == {"services"}
    assert set(config["services"]) == {"sahool-rag-retrieval"}
    service = config["services"]["sahool-rag-retrieval"]
    assert set(service) == {"environment", "volumes"}
    assert (
        service["environment"]["RAG_REINDEX_PROFILE_MANIFEST"]
        == "/etc/sahool/rag-profile/manifest.json"
    )
    for key, variable in [
        ("QDRANT_COLLECTION", "RAG_PROFILE_COLLECTION"),
        ("EMBEDDING_MODEL", "RAG_PROFILE_EMBEDDING_MODEL"),
    ]:
        assert service["environment"][key].startswith("${" + variable + ":?")
    (mount,) = service["volumes"]
    assert mount["source"].startswith("${RAG_PROFILE_MANIFEST_FILE:?")
    assert mount["target"] == "/etc/sahool/rag-profile/manifest.json"
    assert mount["type"] == "bind" and mount["read_only"] is True
    assert mount["bind"]["create_host_path"] is False


def test_base_compose_still_uses_legacy_defaults_without_the_overlay():
    config = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    rag = config["services"]["sahool-rag-retrieval"]
    assert "RAG_REINDEX_PROFILE_MANIFEST" not in rag["environment"]
    assert rag["environment"]["QDRANT_COLLECTION"] == "${QDRANT_COLLECTION:-sahool_agri_kb}"
    assert "volumes" not in rag


def _compose_config(tmp_path, *, with_profile=True, missing=None):
    configured = os.getenv("COMPOSE_TEST_BINARY")
    standalone = configured or shutil.which("docker-compose")
    docker = shutil.which("docker")
    command = [standalone] if standalone else [docker, "compose"] if docker else None
    if command is None:
        if os.getenv("COMPOSE_CONFIG_REQUIRED") == "1":
            pytest.fail("COMPOSE_CONFIG_REQUIRED=1 but Compose is unavailable")
        pytest.skip("Docker Compose binary not installed")
    base = ROOT / "docker-compose.v9.yml"
    # No inherited credentials, .env, daemon calls, builds, or running containers.
    # The unqualified file proves only transport; it cannot pass runtime admission.
    manifest = tmp_path / "not-an-admitted-receipt.json"
    manifest.write_text("{}\n", encoding="utf-8")
    dotenv = tmp_path / "empty.env"
    dotenv.write_text("", encoding="utf-8")
    env = {"PATH": os.getenv("PATH", ""), "COMPOSE_PROJECT_NAME": "rag-profile-config-test"}
    required = re.findall(r"\$\{([A-Z][A-Z0-9_]*):\?", base.read_text(encoding="utf-8"))
    env.update({name: "synthetic-config-only" for name in required})
    env.update(
        {
            "RAG_PROFILE_MANIFEST_FILE": str(manifest),
            "RAG_PROFILE_COLLECTION": "sahool_rag_reindex_operator_v1",
            "RAG_PROFILE_EMBEDDING_MODEL": "nomic-embed-text:latest",
        }
    )
    if missing:
        del env[missing]
    command += ["--env-file", str(dotenv), "-f", str(base)]
    if with_profile:
        command += ["-f", str(ROOT / "docker-compose.rag-profile.yml")]
    return subprocess.run(
        [*command, "config", "--format", "json"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    ), manifest


def test_real_compose_merge_binds_the_readonly_file_without_altering_other_services(tmp_path):
    base_result, _ = _compose_config(tmp_path, with_profile=False)
    merged_result, manifest = _compose_config(tmp_path)
    assert base_result.returncode == 0, base_result.stderr
    assert merged_result.returncode == 0, merged_result.stderr
    base = json.loads(base_result.stdout)
    merged = json.loads(merged_result.stdout)
    rag_base = base["services"].pop("sahool-rag-retrieval")
    rag = merged["services"].pop("sahool-rag-retrieval")
    assert merged == base, "the opt-in must not change any other consumer or resource"
    assert (
        rag["environment"]["RAG_REINDEX_PROFILE_MANIFEST"]
        == "/etc/sahool/rag-profile/manifest.json"
    )
    assert rag["environment"]["QDRANT_COLLECTION"] == "sahool_rag_reindex_operator_v1"
    assert rag["environment"]["EMBEDDING_MODEL"] == "nomic-embed-text:latest"
    (mount,) = rag.pop("volumes")
    assert mount["source"] == str(manifest)
    assert mount["target"] == "/etc/sahool/rag-profile/manifest.json"
    assert mount["read_only"] is True and mount["type"] == "bind"
    # Normalized Compose JSON can omit the bind object for a false default.
    # The overlay source test requires create_host_path: false explicitly.
    assert mount.get("bind", {}).get("create_host_path", False) is False
    for key in PROFILE_ENV:
        rag["environment"].pop(key)
        rag_base["environment"].pop(key, None)
    assert rag == rag_base, "the overlay must preserve the owner's unrelated settings"


@pytest.mark.parametrize(
    "missing",
    [
        "RAG_PROFILE_MANIFEST_FILE",
        "RAG_PROFILE_COLLECTION",
        "RAG_PROFILE_EMBEDDING_MODEL",
    ],
)
def test_real_compose_refuses_each_missing_profile_input_before_startup(tmp_path, missing):
    result, _ = _compose_config(tmp_path, missing=missing)
    assert result.returncode != 0
    assert missing in result.stderr


# Static witnesses that need no helm binary. The lab's mutation run on #1790 (1790-v2)
# found the workflow wiring (W1-W3) and the chart default (V1) unread by any test.
WORKFLOW = ROOT / ".github" / "workflows" / "sahool-production-gates.yml"
HELM_STEP = "Lint and render both overlays with the pinned Helm"
WIRING_TEST = "tests_v9/test_rag_profile_deployment_wiring.py"


def _helm_readiness_step():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["helm-readiness"]["steps"]
    matches = [step for step in steps if step.get("name") == HELM_STEP]
    assert len(matches) == 1, f"expected exactly one {HELM_STEP!r} step"
    return matches[0]


def test_chart_and_overlays_ship_the_retrieval_profile_disabled():
    defaults = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert defaults["ragRetrievalProfile"]["enabled"] is False
    for overlay in OVERLAYS:
        values = yaml.safe_load((CHART / overlay).read_text(encoding="utf-8")) or {}
        assert values.get("ragRetrievalProfile", {}).get("enabled", False) is False, overlay


def test_helm_readiness_makes_a_missing_compose_binary_fatal():
    step = _helm_readiness_step()
    assert str(step["env"].get("COMPOSE_CONFIG_REQUIRED")) == "1"
    assert str(step["env"].get("HELM_RENDER_REQUIRED")) == "1"


def test_helm_readiness_runs_this_file_under_the_helm_selector_before_the_guard():
    script = _helm_readiness_step()["run"]
    helm_run = script[: script.index("helm_render_guard.py")]
    assert "-m helm_render" in helm_run
    assert WIRING_TEST in helm_run


def test_helm_readiness_runs_the_unmarked_compose_witnesses_separately():
    script = _helm_readiness_step()["run"]
    compose_run = script[script.index("helm_render_guard.py") :]
    assert "-m 'not helm_render'" in compose_run
    assert WIRING_TEST in compose_run
    assert "|| rc=$?" in compose_run and 'exit "$rc"' in compose_run


def test_template_mounts_the_profile_read_only_without_rendering():
    """Lab 1790-v2 T1: the profile mount stays readOnly even where no helm binary renders it."""
    template = (CHART / "templates" / "deployments.yaml").read_text(encoding="utf-8")
    match = re.search(
        r"- name: rag-retrieval-profile\n(?P<body>(?:[ \t]+[^\n]*\n)+?)[ \t]*\{\{- end \}\}",
        template,
    )
    assert match, "the rag-retrieval-profile volumeMount is missing from deployments.yaml"
    body = match.group("body")
    assert "mountPath: /etc/sahool/rag-profile" in body
    assert re.search(r"^\s*readOnly: true\s*$", body, re.M), body


PROFILE_GATE = (
    '{{- if and (eq $name "sahool-rag-retrieval") $.Values.ragRetrievalProfile.enabled }}'
)


def _gated_blocks(template):
    """Each block the profile gate opens, up to its first non-indented `{{- end }}`."""
    blocks = []
    for match in re.finditer(re.escape(PROFILE_GATE) + r"\n", template):
        rest = template[match.end() :]
        first = rest.splitlines()[0]
        blocks.append((first.strip(), rest))
    return blocks


def test_every_profile_block_is_gated_to_the_rag_workload_without_rendering():
    """Lab 1790-v3 T1c: dropping the workload condition would put the profile on every
    workload once enabled; only a helm render caught it. Pin the gate on all three blocks."""
    template = (CHART / "templates" / "deployments.yaml").read_text(encoding="utf-8")
    firsts = sorted(first for first, _ in _gated_blocks(template))
    assert firsts == sorted(
        [
            "- name: RAG_REINDEX_PROFILE_MANIFEST",
            "- name: rag-retrieval-profile",
            "- name: rag-retrieval-profile",
        ]
    ), firsts
    for marker in ("RAG_REINDEX_PROFILE_MANIFEST", "rag-retrieval-profile"):
        for line in template.splitlines():
            if f"- name: {marker}" in line:
                index = template.index(line)
                preceding = template[:index].rstrip().splitlines()[-1].strip()
                assert preceding == PROFILE_GATE, (marker, preceding)


def test_profile_volume_is_mandatory_and_exposes_only_the_manifest():
    template = (CHART / "templates" / "deployments.yaml").read_text(encoding="utf-8")
    volume = [
        rest
        for first, rest in _gated_blocks(template)
        if "configMap:" in rest.split("{{- end }}\n        {{- end }}")[0]
    ]
    assert volume, "the gated profile volume definition is missing"
    # The whole gated block, up to its own closing end (8-space indent; the inner
    # configMap/secret end is indented 10). Lab 1790-v4 O2: a second item after
    # `path: manifest.json` must fail, so the items list is compared in full.
    body = volume[0].split("\n        {{- end }}")[0]
    assert "optional: false" in body
    items = [line.strip() for line in body[body.index("items:") :].splitlines()[1:]]
    assert items == [
        "- key: {{ $.Values.ragRetrievalProfile.key | quote }}",
        "path: manifest.json",
    ]


def test_profile_options_are_validated_on_every_render():
    template = (CHART / "templates" / "deployments.yaml").read_text(encoding="utf-8")
    assert '{{- include "sahool.ragRetrievalProfile.validate" . -}}' in template


@pytest.mark.parametrize(
    ("dotenv", "digest", "error"),
    [
        ("", "", "APP_DB_PASSWORD, DB_PASSWORD, ZLMEDIAKIT_IMAGE"),
        ("APP_DB_PASSWORD=example", "1" * 64, "Missing isolated Compose inputs: DB_PASSWORD"),
        ("APP_DB_PASSWORD=example\nDB_PASSWORD=test", "0" * 64, "Invalid ZLMEDIAKIT_IMAGE"),
        ("APP_DB_PASSWORD=example\nDB_PASSWORD=test", "1" * 64, ""),
    ],
)
def test_chaos_preflight_before_writing_env(tmp_path, dotenv, digest, error):
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/sahool-production-gates.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["runtime-stack-e2e-chaos"]["steps"]
    step = next(s for s in steps if s.get("name") == "Check isolated runtime configuration")
    code = step["run"].split("python - <<'PYTHON'\n", 1)[1].split("\nPYTHON", 1)[0]
    (tmp_path / "docker-compose.v9.yml").write_text(
        "services:\n  db:\n    environment:\n"
        + "".join(
            f"      {key}: ${{{key}:?required}}\n"
            for key in ("APP_DB_PASSWORD", "DB_PASSWORD", "ZLMEDIAKIT_IMAGE", "DATABASE_URL")
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(ROOT),
            "SANDBOX_ENV": dotenv,
            "IMAGE_PIN": f"example.invalid/image@sha256:{digest}" if digest else "",
            **{k: os.environ[k] for k in ("SYSTEMROOT", "PATH") if k in os.environ},
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    target = tmp_path / ".env"
    if error:
        assert result.returncode != 0 and error in result.stderr
        assert "example" not in result.stderr
        assert not target.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert "sslmode=verify-full" in target.read_text(encoding="utf-8")
