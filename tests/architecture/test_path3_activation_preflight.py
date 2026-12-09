"""Exercise PATH-3 command sequencing without Docker or live credentials."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40
sys.path.insert(0, str(ROOT / "scripts/ci"))


def valid_manifest():
    keys = [
        "vulnerability_scan_sha256",
        "sbom_cdx_sha256",
        "provenance_verification_sha256",
        "sbom_verification_sha256",
    ]
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/runtime-image-provenance.yml").read_text(encoding="utf-8")
    )
    matrix = workflow["jobs"]["build-and-attest"]["strategy"]["matrix"]["include"]
    return {
        "schema_version": "1.0",
        "source_sha": SHA,
        "images": {
            row["service"]: {
                "service": row["service"],
                "source_sha": SHA,
                "image": f"ghcr.io/kafaat/{row['image_name']}@sha256:" + "b" * 64,
                "evidence": {key: "c" * 64 for key in keys},
            }
            for row in matrix
        },
    }


def merged_config_fixture():
    from path3_verifier_qualification import VERIFIER_IMAGE
    from prepare_attested_runtime_images import DEPENDENCY_MAP, MAP

    images = valid_manifest()["images"]
    services = {
        compose: {"image": images[service]["image"], "pull_policy": "never"}
        for service, compose in (MAP | DEPENDENCY_MAP).items()
    }
    infrastructure = {
        "sahool-postgres",
        "sahool-postgres-tls-init",
        "sahool-migrate",
        "sahool-redis",
        "sahool-redis-state",
    }
    services.update({name: {"image": "upstream-fixture:version"} for name in infrastructure})
    services["sahool-platform"]["depends_on"] = {
        name: {"condition": "service_started"}
        for name in infrastructure | set(DEPENDENCY_MAP.values())
    }
    for service in ("runtime-verifier", "functional-runtime-verifier"):
        services[service] = {
            "image": VERIFIER_IMAGE,
            "pull_policy": "never",
            "networks": {"sahool-internal": {}},
            "environment": {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": "/workspace",
            },
        }
    return {"services": services}


def qualification_fixture():
    return {
        "schema_version": 1,
        "status": "PASS",
        "tested_sha": SHA,
        "checkout_sha": SHA,
        "python_version": "3.12.16",
        "git_version": "git version 2.39.5",
        "runtime_verified": False,
        "production_certified": False,
    }


def setup_activation(
    tmp_path,
    monkeypatch,
    *,
    planned=None,
    failure=None,
    extra_args=(),
    manifest_data=None,
    merged_model=None,
    qualification=None,
):
    spec = importlib.util.spec_from_file_location(
        "path3_activation_test", ROOT / "scripts/ci/path3_runtime_activation.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    plan = tmp_path / "plan.json"
    services = planned or ["weather-service", "soil-service", "sahool-platform"]
    plan.write_text(
        json.dumps({"services": [{"service": s, "probes": ["test"]} for s in services]}),
        encoding="utf-8",
    )
    targets = tmp_path / "targets.json"
    targets.write_text(
        json.dumps(
            {
                "targets": [
                    {
                        "service": s,
                        "resolved": True,
                        "profiles": [],
                        "compose_service": s if s.startswith("sahool-") else "sahool-" + s,
                    }
                    for s in services
                ]
            }
        ),
        encoding="utf-8",
    )
    overlay = tmp_path / "overlay.yml"
    overlay.write_text("services: {}\n", encoding="utf-8")
    path3_overlay = tmp_path / "path3-overlay.yml"
    path3_overlay.write_text("services: {}\n", encoding="utf-8")
    compose = tmp_path / "docker-compose.v9.yml"
    compose.write_text("services: {}\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(valid_manifest() if manifest_data is None else manifest_data), encoding="utf-8"
    )
    for name, value in [
        ("PLAN", plan),
        ("TARGETS", targets),
        ("OVERLAY", overlay),
        ("PATH3_OVERLAY", path3_overlay),
        ("TARGET_ENV", tmp_path / "targets.env"),
    ]:
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(mod.shutil, "which", lambda _: "/fixture/docker")
    monkeypatch.setenv("ENVIRONMENT_ID", "staging-pg16")
    monkeypatch.setenv("TESTED_SHA", SHA)
    monkeypatch.setattr(
        "sys.argv",
        [
            "activate",
            "--environment-id",
            "staging-pg16",
            "--image-manifest",
            str(manifest),
            *extra_args,
        ],
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        output = ""
        if "config" in command:
            output = json.dumps(merged_config_fixture() if merged_model is None else merged_model)
        elif "scripts/ci/path3_verifier_qualification.py" in command:
            output = json.dumps(qualification_fixture() if qualification is None else qualification)
        return subprocess.CompletedProcess(
            command, 1 if failure and failure(command) else 0, output
        )

    monkeypatch.setattr(mod, "run", run)
    return mod, calls


def test_missing_environment_contract_stops_before_docker(tmp_path, monkeypatch):
    mod, calls = setup_activation(
        tmp_path,
        monkeypatch,
        failure=lambda c: any("path3_environment_preflight.py" in s for s in c),
    )
    assert mod.main() == 2
    assert all(c[0] != "docker" for c, _ in calls)


def test_unattested_scope_cannot_be_waived_by_allow_partial(tmp_path, monkeypatch):
    mod, calls = setup_activation(
        tmp_path, monkeypatch, planned=["weather-service", "auth"], extra_args=["--allow-partial"]
    )
    assert mod.main() == 2
    assert all(c[0] != "docker" for c, _ in calls)


def test_preflight_only_never_touches_docker(tmp_path, monkeypatch):
    mod, calls = setup_activation(tmp_path, monkeypatch, extra_args=["--preflight-only"])
    assert mod.main() == 0
    assert all(c[0] != "docker" for c, _ in calls)


@pytest.mark.parametrize("scope", ["subset", "extra_attested", "full_catalog"])
def test_attested_catalog_does_not_authorize_other_measured_scopes(tmp_path, monkeypatch, scope):
    services = ["weather-service", "soil-service", "sahool-platform"]
    if scope == "subset":
        services = ["weather-service"]
    elif scope == "extra_attested":
        services.append("auth-service")
    else:
        services = list(valid_manifest()["images"])
    mod, calls = setup_activation(
        tmp_path, monkeypatch, planned=services, extra_args=["--allow-partial"]
    )
    assert mod.main() == 2
    assert all(c[0] != "docker" for c, _ in calls)


def test_complete_builder_manifest_keeps_startup_and_probes_at_three(tmp_path, monkeypatch):
    selected = {"weather-service", "soil-service", "sahool-platform"}
    args = [argument for service in sorted(selected) for argument in ("--service", service)]
    mod, calls = setup_activation(
        tmp_path, monkeypatch, planned=list(valid_manifest()["images"]), extra_args=args
    )
    assert mod.main() == 0
    commands = [command for command, _ in calls]
    up = next(command for command in commands if "up" in command)
    assert set(up[up.index("--wait-timeout") + 2 :]) == {
        "sahool-weather-service",
        "sahool-soil-service",
        "sahool-platform",
    }
    probe = next(command for command in commands if "runtime-verifier" in command)
    assert {
        probe[index + 1] for index, value in enumerate(probe) if value == "--service"
    } == selected
    functional = [command for command in commands if "functional-runtime-verifier" in command]
    assert len(functional) == 3
    assert {command[command.index("--service") + 1] for command in functional} == selected


def test_config_failure_never_tears_down_any_stack(tmp_path, monkeypatch):
    mod, calls = setup_activation(tmp_path, monkeypatch, failure=lambda c: "config" in c)
    assert mod.main() == 2
    assert not any("up" in c or "down" in c for c, _ in calls)
    command, kwargs = next((c, k) for c, k in calls if "config" in c)
    assert command[-2:] == ["--format", "json"]
    assert kwargs["stdout"] == subprocess.PIPE and kwargs["stderr"] == subprocess.DEVNULL


def test_manifest_precedes_probes_and_probes_receive_it(tmp_path, monkeypatch):
    mod, calls = setup_activation(tmp_path, monkeypatch)
    assert mod.main() == 0
    commands = [c for c, _ in calls]
    manifest_index = next(
        i for i, c in enumerate(commands) if "scripts/ci/runtime_deployment_manifest.py" in c
    )
    probe_index = next(i for i, c in enumerate(commands) if "runtime-verifier" in c)
    assert manifest_index < probe_index
    probe = commands[probe_index]
    assert "--deployment-manifest" in probe and "SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY" in probe
    up = next(c for c in commands if "up" in c)
    assert "--no-build" in up
    assert up[up.index("--env-file") + 1] == "/dev/null"
    assert set(up[-3:]) == {"sahool-weather-service", "sahool-soil-service", "sahool-platform"}


def test_manifest_failure_stops_probes_and_cleans_owned_stack(tmp_path, monkeypatch):
    mod, calls = setup_activation(
        tmp_path, monkeypatch, failure=lambda c: "scripts/ci/runtime_deployment_manifest.py" in c
    )
    assert mod.main() == 1
    assert not any("runtime-verifier" in c or "functional-runtime-verifier" in c for c, _ in calls)
    assert sum("down" in c for c, _ in calls) == 1


@pytest.mark.parametrize(
    "kind",
    [
        "empty_rows",
        "tag_only",
        "wrong_row_sha",
        "missing_evidence",
        "wrong_schema",
        "unmeasured_source",
        "unmeasured_digest",
        "unmeasured_evidence",
    ],
)
def test_invalid_manifest_is_rejected_before_any_docker_command(tmp_path, monkeypatch, kind):
    value = valid_manifest()
    row = value["images"]["weather-service"]
    if kind == "empty_rows":
        value["images"] = {name: {} for name in value["images"]}
    elif kind == "tag_only":
        row["image"] = "ghcr.io/kafaat/weather-service:latest"
    elif kind == "wrong_row_sha":
        row["source_sha"] = "f" * 40
    elif kind == "missing_evidence":
        row.pop("evidence")
    elif kind == "wrong_schema":
        value["schema_version"] = "unexpected"
    elif kind == "unmeasured_source":
        value["images"]["raster-service"]["source_sha"] = "f" * 40
    elif kind == "unmeasured_digest":
        value["images"]["raster-service"]["image"] = "ghcr.io/kafaat/sahool-raster-service:latest"
    elif kind == "unmeasured_evidence":
        value["images"]["raster-service"]["evidence"]["sbom_verification_sha256"] = "invalid"
    mod, calls = setup_activation(tmp_path, monkeypatch, manifest_data=value)
    assert mod.main() == 2
    assert all(c[0] != "docker" for c, _ in calls)


def load_qualifier():
    import path3_verifier_qualification

    return path3_verifier_qualification


def test_verifier_qualification_requires_real_checkout_and_git(monkeypatch):
    qualifier = load_qualifier()
    monkeypatch.setattr(qualifier, "checkout_sha", lambda: SHA)
    monkeypatch.setattr(qualifier.sys, "version_info", (3, 12, 16))
    monkeypatch.setattr(
        qualifier.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "git version 2.39.5\n"),
    )
    result = qualifier.qualify(SHA)
    assert result["checkout_sha"] == result["tested_sha"] == SHA
    assert result["status"] == "PASS"
    assert result["runtime_verified"] is False
    assert result["production_certified"] is False
    monkeypatch.setattr(qualifier, "checkout_sha", lambda: "f" * 40)
    with pytest.raises(ValueError, match="checkout_sha_mismatch"):
        qualifier.qualify(SHA)


@pytest.mark.parametrize("failure", ["git_missing", "python_version", "invalid_sha"])
def test_verifier_qualification_fails_closed(monkeypatch, failure):
    qualifier = load_qualifier()
    monkeypatch.setattr(qualifier, "checkout_sha", lambda: SHA)
    monkeypatch.setattr(qualifier.sys, "version_info", (3, 12, 16))

    def missing_git(*args, **kwargs):
        raise FileNotFoundError("fixture-git-absent")

    monkeypatch.setattr(qualifier.subprocess, "run", missing_git)
    if failure == "python_version":
        monkeypatch.setattr(qualifier.sys, "version_info", (3, 11, 0))
    with pytest.raises(ValueError):
        qualifier.qualify("invalid" if failure == "invalid_sha" else SHA)


def test_path3_verifier_override_pins_tool_and_only_resets_local_collisions():
    from path3_environment_preflight import DataLoader

    qualifier = load_qualifier()
    data = yaml.load(
        (ROOT / "docker-compose.path3-verification.yml").read_text(encoding="utf-8"),
        Loader=DataLoader,
    )["services"]
    for service in ("runtime-verifier", "functional-runtime-verifier"):
        row = data[service]
        assert row["image"] == qualifier.VERIFIER_IMAGE
        assert row["pull_policy"] == "never"
        assert row["environment"]["GIT_CONFIG_COUNT"] == "1"
        assert row["environment"]["GIT_CONFIG_KEY_0"] == "safe.directory"
        assert row["environment"]["GIT_CONFIG_VALUE_0"] == "/workspace"
    for service in ("sahool-soil-service", "sahool-field-segmentation"):
        assert data[service]["container_name"] is None
    for service in ("sahool-postgres", "raster-tiler-service"):
        assert data[service]["ports"] == []


@pytest.mark.parametrize(
    "kind",
    [
        "application_tag",
        "inherited_build",
        "implicit_pull",
        "verifier_tag",
        "wildcard_trust",
        "fixed_name",
        "published_port",
        "unreviewed_dependency",
        "missing_dependency",
    ],
)
def test_merged_model_failures_stop_before_pull_or_stack_start(tmp_path, monkeypatch, kind):
    model = merged_config_fixture()
    services = model["services"]
    if kind == "application_tag":
        services["raster-tiler-service"]["image"] = "ghcr.io/kafaat/raster-tiler-service:latest"
    elif kind == "inherited_build":
        services["sahool-field-segmentation"]["build"] = {"context": "."}
    elif kind == "implicit_pull":
        services["sahool-weather-service"].pop("pull_policy")
    elif kind == "verifier_tag":
        services["runtime-verifier"]["image"] = "python:3.12-alpine"
    elif kind == "wildcard_trust":
        services["functional-runtime-verifier"]["environment"]["GIT_CONFIG_VALUE_0"] = "*"
    elif kind == "fixed_name":
        services["sahool-soil-service"]["container_name"] = "shared-soil"
    elif kind == "published_port":
        services["sahool-postgres"]["ports"] = [{"published": "5432", "target": 5432}]
    elif kind == "unreviewed_dependency":
        services["sahool-platform"]["depends_on"]["new-fixture"] = {}
        services["new-fixture"] = {"image": "new-fixture:1"}
    else:
        del services["sahool-postgres"]
    mod, calls = setup_activation(tmp_path, monkeypatch, merged_model=model)
    assert mod.main() == 2
    assert not any("up" in c or "down" in c or "pull" in c or "run" in c for c, _ in calls)


@pytest.mark.parametrize("kind", ["pull_failed", "container_failed", "wrong_sha", "missing_git"])
def test_verifier_qualification_failure_never_starts_or_cleans_stack(tmp_path, monkeypatch, kind):
    result = qualification_fixture()
    if kind == "wrong_sha":
        result["checkout_sha"] = "f" * 40
    if kind == "missing_git":
        result.pop("git_version")
    mod, calls = setup_activation(
        tmp_path,
        monkeypatch,
        qualification=result,
        failure=lambda c: (
            (kind == "pull_failed" and "pull" in c)
            or (kind == "container_failed" and "scripts/ci/path3_verifier_qualification.py" in c)
        ),
    )
    assert mod.main() == 2
    assert not any("up" in c or "down" in c for c, _ in calls)
    assert not (tmp_path / "runtime-verification/preflight/verifier-qualification.json").exists()


def test_qualification_isolated_before_up_and_path3_overlay_is_last(tmp_path, monkeypatch):
    mod, calls = setup_activation(tmp_path, monkeypatch)
    assert mod.main() == 0
    commands = [c for c, _ in calls]
    qualification = next(c for c in commands if "scripts/ci/path3_verifier_qualification.py" in c)
    up = next(c for c in commands if "up" in c)
    assert commands.index(qualification) < commands.index(up)
    assert qualification[qualification.index("--network") + 1] == "none"
    assert qualification[qualification.index("--pull") + 1] == "never"
    assert (
        "--read-only" in qualification
        and "readonly" in qualification[qualification.index("--mount") + 1]
    )
    assert "GIT_CONFIG_VALUE_0=/workspace" in qualification
    assert "SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY" not in qualification
    assert "PATH3_ATTESTATION_KEY" not in qualification
    for command in commands:
        if command[:2] == ["docker", "compose"]:
            files = [command[i + 1] for i, value in enumerate(command) if value == "-f"]
            assert files[-2:] == [str(mod.OVERLAY), str(mod.PATH3_OVERLAY)]
    receipt = json.loads(
        (tmp_path / "runtime-verification/preflight/verifier-qualification.json").read_text(
            encoding="utf-8"
        )
    )
    assert receipt["authority"] == "producer-diagnostic-only"
    assert receipt["runtime_verified"] is False
