"""Regression tests for the image boundary used by PATH-3 bootstrap."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts/ci"))
SHA = "a" * 40
IMAGE_ID = "sha256:" + "b" * 64
IMAGE_REF = "ghcr.io/kafaat/soil@sha256:" + "c" * 64


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/ci" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def builder_workflow():
    return yaml.safe_load(
        (ROOT / ".github/workflows/runtime-image-provenance.yml").read_text(encoding="utf-8")
    )


def builder_matrix():
    return builder_workflow()["jobs"]["build-and-attest"]["strategy"]["matrix"]["include"]


def publisher_python():
    steps = builder_workflow()["jobs"]["publish-manifest"]["steps"]
    script = next(
        step["run"] for step in steps if step.get("name") == "Assemble immutable image manifest"
    )
    return script.split("python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


def manifest(module):
    return {
        "schema_version": "1.0",
        "source_sha": SHA,
        "images": {
            row["service"]: {
                "service": row["service"],
                "image": f"ghcr.io/kafaat/{row['image_name']}@sha256:" + "c" * 64,
                "source_sha": SHA,
                "evidence": {key: "d" * 64 for key in module.EVIDENCE_DIGESTS},
            }
            for row in builder_matrix()
        },
    }


def test_builder_catalog_matches_matrix_and_publisher_expected_set():
    mod = load("prepare_attested_runtime_images")
    matrix_services = [row["service"] for row in builder_matrix()]
    expected_assignments = [
        node.value
        for node in ast.walk(ast.parse(publisher_python()))
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "expected" for target in node.targets)
    ]
    assert len(expected_assignments) == 1
    assert len(matrix_services) == len(set(matrix_services))
    assert (
        set(mod.BUILDER_SERVICES)
        == set(matrix_services)
        == ast.literal_eval(expected_assignments[0])
    )
    assert mod.BUILDER_IMAGE_NAMES == {
        row["service"]: row["image_name"] for row in builder_matrix()
    }
    assert set(mod.MAP) == {"weather-service", "soil-service", "sahool-platform"}
    assert mod.DEPENDENCY_MAP == {
        "raster-tiler-service": "raster-tiler-service",
        "field-segmentation": "sahool-field-segmentation",
    }
    assert not set(mod.MAP) & set(mod.DEPENDENCY_MAP)


def test_segmentation_joins_the_existing_attested_builder():
    assert [row for row in builder_matrix() if row["service"] == "field-segmentation"] == [
        {
            "service": "field-segmentation",
            "dockerfile": "services/field-segmentation/Dockerfile",
            "image_name": "sahool-field-segmentation",
        }
    ]


def test_actual_publisher_manifest_is_accepted_without_dropping_images(tmp_path):
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    fragments = tmp_path / "image-manifest-fragments"
    fragments.mkdir()
    for service, row in value["images"].items():
        (fragments / f"{service}.json").write_text(json.dumps(row), encoding="utf-8")
    subprocess.run(
        [sys.executable, "-B", "-c", publisher_python()],
        cwd=tmp_path,
        env={
            "SOURCE_SHA": SHA,
            "GITHUB_REPOSITORY": "kafaat/ai_platform_complete_v2.0.0_enhanced",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ID": "1",
        },
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    published_path = tmp_path / "runtime-image-manifest.json"
    original_bytes = published_path.read_bytes()
    published = json.loads(original_bytes)
    images = mod.validate_manifest(published, SHA)
    assert images == value["images"]
    assert set(images) == {row["service"] for row in builder_matrix()}
    assert len(images) == 11
    assert published_path.read_bytes() == original_bytes


def test_previous_builder_catalog_without_segmentation_is_rejected():
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    value["images"].pop("field-segmentation", None)
    with pytest.raises(ValueError, match="image_manifest_service_set_mismatch"):
        mod.validate_manifest(value, SHA)


@pytest.mark.parametrize("service", [row["service"] for row in builder_matrix()])
def test_manifest_cannot_substitute_another_builder_image_for_a_service(service):
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    replacement = next(row for name, row in value["images"].items() if name != service)
    value["images"][service]["image"] = replacement["image"]
    with pytest.raises(ValueError, match=f"image_manifest_repository_mismatch:{service}"):
        mod.validate_manifest(value, SHA)


@pytest.mark.parametrize("service", [row["service"] for row in builder_matrix()])
def test_manifest_image_namespace_is_bound_to_the_repository_owner(service):
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    row = value["images"][service]
    row["image"] = row["image"].replace("ghcr.io/kafaat/", "ghcr.io/another-owner/")
    with pytest.raises(ValueError, match=f"image_manifest_repository_mismatch:{service}"):
        mod.validate_manifest(value, SHA)


@pytest.mark.parametrize("service", [row["service"] for row in builder_matrix()])
@pytest.mark.parametrize("identity", [None, "different-service"])
def test_manifest_row_identity_must_match_its_builder_service(service, identity):
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    row = value["images"][service]
    if identity is None:
        row.pop("service")
    else:
        row["service"] = identity
    with pytest.raises(ValueError, match=f"image_manifest_service_identity_mismatch:{service}"):
        mod.validate_manifest(value, SHA)


@pytest.mark.parametrize("service", ["raster-tiler-service", "field-segmentation"])
@pytest.mark.parametrize("kind", ["source", "digest", "missing_evidence", "malformed_evidence"])
def test_dependency_rows_require_the_same_source_digest_and_evidence(service, kind):
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    row = value["images"][service]
    if kind == "source":
        row["source_sha"] = "f" * 40
        diagnostic = "row_source_mismatch"
    elif kind == "digest":
        row["image"] = row["image"].split("@", 1)[0] + ":latest"
        diagnostic = "reference_invalid"
    elif kind == "missing_evidence":
        row.pop("evidence")
        diagnostic = "evidence_invalid"
    else:
        row["evidence"]["provenance_verification_sha256"] = "not-a-sha256"
        diagnostic = "evidence_invalid"
    with pytest.raises(ValueError, match=f"image_manifest_{diagnostic}:{service}"):
        mod.validate_manifest(value, SHA)


@pytest.mark.parametrize(
    ("kind", "diagnostic"),
    [
        ("measured_only", "service_set_mismatch"),
        ("missing", "service_set_mismatch"),
        ("unknown", "service_set_mismatch"),
        ("row_type", "row_invalid:raster-service"),
        ("source", "row_source_mismatch:raster-service"),
        ("digest", "reference_invalid:raster-service"),
        ("missing_evidence", "evidence_invalid:raster-service"),
        ("malformed_evidence", "evidence_invalid:raster-service"),
    ],
)
def test_full_catalog_including_unmeasured_rows_is_validated(kind, diagnostic):
    mod = load("prepare_attested_runtime_images")
    value = manifest(mod)
    row = value["images"]["raster-service"]
    if kind == "measured_only":
        value["images"] = {
            name: record for name, record in value["images"].items() if name in mod.MAP
        }
    elif kind == "missing":
        value["images"].pop("agriai-engine")
    elif kind == "unknown":
        value["images"]["undeclared-service"] = row
    elif kind == "row_type":
        value["images"]["raster-service"] = None
    elif kind == "source":
        row["source_sha"] = "f" * 40
    elif kind == "digest":
        row["image"] = "ghcr.io/kafaat/sahool-raster-service:latest"
    elif kind == "missing_evidence":
        row.pop("evidence")
    elif kind == "malformed_evidence":
        row["evidence"]["sbom_verification_sha256"] = "not-a-sha256"
    with pytest.raises(ValueError, match="image_manifest_" + diagnostic):
        mod.validate_manifest(value, SHA)


def test_generated_overlay_removes_inherited_build(tmp_path, monkeypatch):
    mod = load("prepare_attested_runtime_images")
    src, dst = tmp_path / "manifest.json", tmp_path / "overlay.yml"
    src.write_text(json.dumps(manifest(mod)), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["prepare", "--manifest", str(src), "--tested-sha", SHA, "--output", str(dst)]
    )
    assert mod.main() == 0
    assert dst.read_text(encoding="utf-8").count("build: !reset null") == 5
    assert dst.read_text(encoding="utf-8").count("pull_policy: never") == 5
    overlay = yaml.load(dst.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    deployed = mod.MAP | mod.DEPENDENCY_MAP
    assert set(overlay["services"]) == set(deployed.values())
    assert {row["image"] for row in overlay["services"].values()} == {
        manifest(mod)["images"][service]["image"] for service in deployed
    }
    assert set(mod.MAP) == {"weather-service", "soil-service", "sahool-platform"}


def test_support_map_matches_source_built_compose_dependency_closure():
    mod = load("prepare_attested_runtime_images")
    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    pending = list(mod.MAP.values())
    closure = set()
    while pending:
        service = pending.pop()
        if service in closure:
            continue
        closure.add(service)
        pending.extend(services[service].get("depends_on", {}))
    source_built = {service for service in closure if services[service].get("build")}
    deployed = mod.MAP | mod.DEPENDENCY_MAP
    assert set(deployed.values()) == source_built
    matrix = {row["service"]: row for row in builder_matrix()}
    for service, compose_service in deployed.items():
        assert services[compose_service]["build"]["dockerfile"] == matrix[service]["dockerfile"]


def test_extra_manifest_service_is_rejected(tmp_path, monkeypatch):
    mod = load("prepare_attested_runtime_images")
    src, dst = tmp_path / "manifest.json", tmp_path / "overlay.yml"
    value = manifest(mod)
    value["images"]["undeclared-service"] = next(iter(value["images"].values()))
    src.write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["prepare", "--manifest", str(src), "--tested-sha", SHA, "--output", str(dst)]
    )
    assert mod.main() == 1
    assert not dst.exists()


def inspect_fixture(monkeypatch, *, image_ref=IMAGE_REF, image_sha=SHA, container_sha=SHA):
    mod = load("runtime_deployment_manifest")
    labels = {
        "io.sahool.service": "soil-service",
        "org.opencontainers.image.revision": image_sha,
        "io.sahool.build-id": "built-by-trusted-builder",
        "org.opencontainers.image.source": "https://github.com/kafaat/repo",
        "org.opencontainers.image.ref.name": "refs/heads/main",
    }
    container = {
        "Image": IMAGE_ID,
        "Config": {"Labels": {**labels, "org.opencontainers.image.revision": container_sha}},
    }
    image = {"Id": IMAGE_ID, "RepoDigests": [image_ref], "Config": {"Labels": labels}}
    calls = []

    def run(args):
        calls.append(args)
        if args[-3:] == ["ps", "-q", "sahool-soil-service"]:
            return "container-1"
        if args in (
            ["docker", "inspect", "container-1"],
            ["docker", "container", "inspect", "container-1"],
        ):
            return json.dumps([container])
        if args == ["docker", "image", "inspect", IMAGE_ID]:
            return json.dumps([image])
        raise AssertionError(args)

    monkeypatch.setattr(mod, "run", run)
    return mod, calls


def test_repo_digest_comes_from_image_inspect_not_container(monkeypatch):
    mod, calls = inspect_fixture(monkeypatch)
    result = mod.inspect(["docker", "compose"], "sahool-soil-service", IMAGE_REF)
    assert result["image_digest"] == IMAGE_REF.rsplit("@", 1)[1]
    assert result["docker_config_digest"] == IMAGE_ID
    assert ["docker", "image", "inspect", IMAGE_ID] in calls


def test_container_labels_cannot_spoof_immutable_image_identity(monkeypatch):
    mod, _ = inspect_fixture(monkeypatch, container_sha="f" * 40)
    result = mod.inspect(["docker", "compose"], "sahool-soil-service", IMAGE_REF)
    assert result["git_sha"] == SHA


def test_different_registry_digest_is_still_rejected(monkeypatch):
    mod, _ = inspect_fixture(monkeypatch, image_ref=IMAGE_REF.replace("c" * 64, "e" * 64))
    with pytest.raises(ValueError, match="attested pull-by-digest"):
        mod.inspect(["docker", "compose"], "sahool-soil-service", IMAGE_REF)


@pytest.mark.parametrize("reference", [None, "", "ghcr.io/kafaat/soil:latest"])
def test_inspect_rejects_missing_or_mutable_attested_reference_before_docker(
    monkeypatch, reference
):
    mod, calls = inspect_fixture(monkeypatch)
    with pytest.raises(ValueError):
        mod.inspect(["docker", "compose"], "sahool-soil-service", reference)
    assert calls == []


def test_deployment_manifest_rejects_empty_image_rows_before_docker(tmp_path, monkeypatch):
    mod = load("runtime_deployment_manifest")
    preparer = load("prepare_attested_runtime_images")
    value = manifest(preparer)
    value["images"] = {name: {} for name in value["images"]}
    src = tmp_path / "manifest.json"
    src.write_text(json.dumps(value), encoding="utf-8")
    calls = []

    def run(args):
        calls.append(args)
        raise AssertionError("Docker must not be called for an invalid manifest")

    monkeypatch.setattr(mod, "run", run)
    assert (
        mod.main(
            ["--tested-sha", SHA, "--compose-file", "compose.yml", "--image-manifest", str(src)]
        )
        == 1
    )
    assert calls == []


def test_deployment_manifest_uses_same_explicit_empty_env_file(tmp_path, monkeypatch):
    mod = load("runtime_deployment_manifest")
    preparer = load("prepare_attested_runtime_images")
    src, dst = tmp_path / "manifest.json", tmp_path / "deployment.json"
    src.write_text(json.dumps(manifest(preparer)), encoding="utf-8")
    calls = []

    def inspect(args, compose_service, expected_image):
        calls.append((args, compose_service, expected_image))
        service = next(name for name, value in mod.SERVICES.items() if value == compose_service)
        return {
            "service": service,
            "git_sha": SHA,
            "build_id": "fixture",
            "registry_reference": expected_image,
        }

    monkeypatch.setattr(mod, "inspect", inspect)
    assert (
        mod.main(
            [
                "--tested-sha",
                SHA,
                "--compose-file",
                "compose.yml",
                "--image-manifest",
                str(src),
                "--output",
                str(dst),
            ]
        )
        == 0
    )
    assert len(calls) == 3
    assert {service for _, service, _ in calls} == set(preparer.MAP.values())
    assert set(json.loads(dst.read_text(encoding="utf-8"))["services"]) == set(preparer.MAP)
    assert all(
        command[:4] == ["docker", "compose", "--env-file", "/dev/null"] for command, _, _ in calls
    )
