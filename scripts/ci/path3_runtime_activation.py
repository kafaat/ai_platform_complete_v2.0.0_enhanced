#!/usr/bin/env python3
"""Activate a compose stack and collect fail-closed runtime evidence for PATH-3."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

try:
    from .path3_verifier_qualification import VERIFIER_IMAGE, validate_result
    from .prepare_attested_runtime_images import DEPENDENCY_MAP, MAP, validate_manifest
except ImportError:  # Direct execution: python scripts/ci/path3_runtime_activation.py
    from path3_verifier_qualification import VERIFIER_IMAGE, validate_result
    from prepare_attested_runtime_images import DEPENDENCY_MAP, MAP, validate_manifest

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / "runtime-verification/generated/runtime_probe_plan.json"
TARGETS = ROOT / "runtime-verification/generated/compose_runtime_targets.json"
TARGET_ENV = ROOT / "runtime-verification/generated/compose_runtime_targets.env"
RESOLVER = ROOT / "scripts/ci/compose_runtime_target_resolver.py"
OVERLAY = ROOT / "docker-compose.runtime-verification.yml"
PATH3_OVERLAY = ROOT / "docker-compose.path3-verification.yml"
INFRASTRUCTURE = {
    "sahool-postgres",
    "sahool-postgres-tls-init",
    "sahool-migrate",
    "sahool-redis",
    "sahool-redis-state",
}


def validate_merged_config(value: object, images: dict) -> None:
    """Check real Compose output; never log expanded environment values.

    The five application images are subject to the source-attestation contract.
    Upstream database/cache/TLS images retain the base configuration and still need
    owner provisioning review; the tool image has its own pinned upstream identity.
    """
    if not isinstance(value, dict) or not isinstance(value.get("services"), dict):
        raise ValueError("compose_model_invalid")
    services = value["services"]
    applications = MAP | DEPENDENCY_MAP
    for service, compose in applications.items():
        row = services.get(compose, {})
        if (
            not isinstance(row, dict)
            or row.get("image") != images[service]["image"]
            or row.get("build")
            or row.get("pull_policy") != "never"
        ):
            raise ValueError("compose_application_identity_mismatch")
    closure: set[str] = set()
    pending = list(MAP.values())
    while pending:
        name = pending.pop()
        if name in closure:
            continue
        row = services.get(name)
        if not isinstance(row, dict):
            raise ValueError("compose_dependency_missing")
        closure.add(name)
        dependencies = row.get("depends_on", {})
        if not isinstance(dependencies, (dict, list)):
            raise ValueError("compose_dependencies_invalid")
        pending.extend(dependencies)
    if closure != set(applications.values()) | INFRASTRUCTURE:
        raise ValueError("compose_dependency_closure_changed")
    for name in closure:
        if services[name].get("container_name") or services[name].get("ports"):
            raise ValueError("compose_project_isolation_missing")
    for name in ("runtime-verifier", "functional-runtime-verifier"):
        row = services.get(name, {})
        environment = row.get("environment", {})
        if (
            row.get("image") != VERIFIER_IMAGE
            or row.get("pull_policy") != "never"
            or row.get("build")
            or "sahool-internal" not in row.get("networks", {})
            or environment.get("GIT_CONFIG_COUNT") != "1"
            or environment.get("GIT_CONFIG_KEY_0") != "safe.directory"
            or environment.get("GIT_CONFIG_VALUE_0") != "/workspace"
        ):
            raise ValueError("compose_verifier_identity_mismatch")


def qualify_verifier(tested_sha: str) -> int:
    if run(["docker", "pull", VERIFIER_IMAGE]).returncode:
        print("PATH3_PREFLIGHT: pinned verifier pull failed", file=sys.stderr)
        return 2
    command = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--mount",
        f"type=bind,source={ROOT},target=/workspace,readonly",
        "--workdir",
        "/workspace",
        "--env",
        "GIT_CONFIG_COUNT=1",
        "--env",
        "GIT_CONFIG_KEY_0=safe.directory",
        "--env",
        "GIT_CONFIG_VALUE_0=/workspace",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--entrypoint",
        "python",
        VERIFIER_IMAGE,
        "scripts/ci/path3_verifier_qualification.py",
        "--tested-sha",
        tested_sha,
    ]
    result = run(
        command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8"
    )
    try:
        if result.returncode:
            raise ValueError("verifier_qualification_failed")
        receipt = validate_result(json.loads(result.stdout), tested_sha)
    except (TypeError, ValueError):
        print("PATH3_PREFLIGHT: verifier qualification failed", file=sys.stderr)
        return 2
    receipt.update({"image": VERIFIER_IMAGE, "authority": "producer-diagnostic-only"})
    output = ROOT / "runtime-verification/preflight/verifier-qualification.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return 0


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    print("+", " ".join(map(str, command)), flush=True)
    return subprocess.run(command, cwd=ROOT, check=False, **kwargs)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compose-file", action="append", dest="compose_files")
    parser.add_argument("--environment-id", required=True)
    parser.add_argument("--image-manifest", required=True)
    parser.add_argument("--service", action="append", dest="services")
    parser.add_argument("--startup-timeout", type=int, default=180)
    parser.add_argument("--keep-stack", action="store_true")
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Validate environment and attested scope without Docker mutation.",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Probe only compose-resolved services and retain unresolved services as explicit blockers.",
    )
    args = parser.parse_args()

    compose_files = args.compose_files or ["docker-compose.v9.yml"]
    composes = [ROOT / f for f in compose_files]
    for compose in composes:
        if not compose.exists():
            print(f"compose file missing: {compose}", file=sys.stderr)
            return 2
    compose = composes[0]
    if not OVERLAY.exists() or not PATH3_OVERLAY.exists():
        print(f"runtime verification overlay missing: {OVERLAY}", file=sys.stderr)
        return 2

    if os.getenv("ENVIRONMENT_ID") != args.environment_id:
        print("PATH3_PREFLIGHT: environment CLI/env mismatch", file=sys.stderr)
        return 2
    env_guard = [sys.executable, "scripts/ci/path3_environment_preflight.py", "--mode", "runtime"]
    for item in composes:
        env_guard += ["--compose-file", str(item)]
    if run(env_guard).returncode:
        return 2

    resolver_cmd = [sys.executable, str(RESOLVER), "--compose-file", str(compose), "--generate"]
    if run(resolver_cmd).returncode:
        return 1

    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    targets = json.loads(TARGETS.read_text(encoding="utf-8"))["targets"]
    target_by_service = {row["service"]: row for row in targets}
    planned = {row["service"] for row in plan["services"] if row.get("probes")}
    selected = set(args.services or planned)
    unknown = sorted(selected - planned)
    if unknown:
        print("Unknown or non-probe services: " + ", ".join(unknown), file=sys.stderr)
        return 2

    unresolved = sorted(
        service for service in selected if not target_by_service.get(service, {}).get("resolved")
    )
    if unresolved and not args.allow_partial:
        print("PATH-3 target resolution blockers: " + ", ".join(unresolved), file=sys.stderr)
        print("Use --allow-partial only for explicitly partial runtime evidence.", file=sys.stderr)
        return 2
    selected -= set(unresolved)
    if not selected:
        print("No resolved services selected for probing", file=sys.stderr)
        return 2

    try:
        image_manifest = json.loads((ROOT / args.image_manifest).read_text(encoding="utf-8"))
        images = validate_manifest(image_manifest, os.getenv("TESTED_SHA", ""))
    except (OSError, UnicodeError, ValueError, TypeError):
        print("PATH3_PREFLIGHT: invalid or mismatched image manifest", file=sys.stderr)
        return 2
    measured_scope = set(MAP)
    out_of_scope = sorted(selected - measured_scope)
    if out_of_scope:
        print(
            "PATH3_PREFLIGHT: selected services outside the PATH-3 measured scope: "
            + ", ".join(out_of_scope),
            file=sys.stderr,
        )
        print(
            "Approve a measured scope change; allow-partial does not waive this gate.",
            file=sys.stderr,
        )
        return 2
    if selected != measured_scope:
        print(
            "PATH3_PREFLIGHT: selected scope must cover the complete PATH-3 measured scope",
            file=sys.stderr,
        )
        return 2
    compose_targets = sorted(
        {
            row["compose_service"]
            for service in selected
            for row in (
                [target_by_service[service]] + target_by_service[service].get("members", [])
            )
            if row.get("compose_service")
        }
    )
    if not compose_targets:
        print("PATH3_PREFLIGHT: selected scope has no Compose targets", file=sys.stderr)
        return 2
    if args.preflight_only:
        print("PATH3_PREFLIGHT: environment and selected image scope valid; no runtime claim")
        return 0

    if not shutil.which("docker"):
        print("BLOCKED_ENVIRONMENT: docker CLI missing", file=sys.stderr)
        return 2
    if run(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        print("BLOCKED_ENVIRONMENT: docker daemon unreachable", file=sys.stderr)
        return 2

    required_profiles = sorted(
        {
            profile
            for service in selected
            for profile in target_by_service.get(service, {}).get("profiles", [])
        }
    )
    compose_args = ["docker", "compose", "--env-file", "/dev/null"]
    for item in composes:
        compose_args += ["-f", str(item)]
    compose_args += ["-f", str(OVERLAY), "-f", str(PATH3_OVERLAY)]
    profile_args = [arg for profile in required_profiles for arg in ("--profile", profile)]
    model = run(
        compose_args
        + profile_args
        + ["--profile", "runtime-verification", "config", "--format", "json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    try:
        if model.returncode:
            raise ValueError("compose_config_failed")
        validate_merged_config(json.loads(model.stdout), images)
    except (TypeError, ValueError):
        print(
            "PATH3_PREFLIGHT: Compose validation failed (expanded values suppressed)",
            file=sys.stderr,
        )
        return 2
    if qualify_verifier(os.getenv("TESTED_SHA", "")):
        return 2
    stack_started = False
    try:
        stack_started = True
        if run(
            compose_args
            + profile_args
            + ["up", "-d", "--no-build", "--wait", "--wait-timeout", str(args.startup_timeout)]
            + compose_targets
        ).returncode:
            return 1

        # Runtime Evidence Trust Hardening: bind functional receipts to the exact
        # running image IDs and immutable OCI labels before executing live probes.
        manifest_cmd = [
            sys.executable,
            "scripts/ci/runtime_deployment_manifest.py",
            "--tested-sha",
            os.getenv("TESTED_SHA", ""),
        ]
        for item in composes:
            manifest_cmd += ["--compose-file", str(item)]
        manifest_cmd += ["--compose-file", str(OVERLAY), "--compose-file", str(PATH3_OVERLAY)]
        if args.image_manifest:
            manifest_cmd += ["--image-manifest", args.image_manifest]
        manifest_rc = run(manifest_cmd).returncode
        if manifest_rc:
            return 1

        batch = (
            compose_args
            + profile_args
            + [
                "--profile",
                "runtime-verification",
                "run",
                "--rm",
                "--env-file",
                str(TARGET_ENV),
                "-e",
                f"TESTED_SHA={os.getenv('TESTED_SHA', '')}",
                "-e",
                "SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY",
                "-e",
                "GITHUB_RUN_ID",
                "runtime-verifier",
                "--environment-id",
                args.environment_id,
                "--deployment-manifest",
                "/workspace/runtime-verification/generated/functional_deployment_manifest.json",
            ]
        )
        for service in sorted(selected):
            batch.extend(["--service", service])
        probe_rc = run(batch).returncode

        functional_rc = 0
        functional_targets = {
            "weather-service": "http://sahool-weather-service:8000",
            "soil-service": "http://sahool-soil-service:8000",
            "sahool-platform": "http://sahool-platform:8000",
        }
        if manifest_rc == 0:
            for service, base_url in functional_targets.items():
                cmd = (
                    compose_args
                    + profile_args
                    + [
                        "--profile",
                        "runtime-verification",
                        "run",
                        "--rm",
                        "-e",
                        "SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY",
                        "-e",
                        "GITHUB_RUN_ID",
                        "-e",
                        "SAHOOL_AGENT_TOKEN",
                        "-e",
                        "SAHOOL_PLATFORM_PROBE_JWT",
                        "functional-runtime-verifier",
                        "--run",
                        "--service",
                        service,
                        "--base-url",
                        base_url,
                        "--environment-id",
                        args.environment_id,
                        "--tested-sha",
                        os.getenv("TESTED_SHA", ""),
                        "--deployment-manifest",
                        "/workspace/runtime-verification/generated/functional_deployment_manifest.json",
                    ]
                )
                functional_rc |= run(cmd).returncode
        else:
            functional_rc = 1

        ingestion_rc = run(
            [sys.executable, "scripts/ci/runtime_evidence_ingestion.py", "--generate"]
        ).returncode
        certification_rc = run(
            [sys.executable, "scripts/ci/runtime_certification_gate.py", "--generate"]
        ).returncode
        if unresolved:
            print("Partial PATH-3 blockers retained: " + ", ".join(unresolved), file=sys.stderr)
        return (
            1 if probe_rc or manifest_rc or functional_rc or ingestion_rc or certification_rc else 0
        )
    finally:
        if stack_started and not args.keep_stack:
            run(compose_args + ["down", "--remove-orphans"])


if __name__ == "__main__":
    raise SystemExit(main())
