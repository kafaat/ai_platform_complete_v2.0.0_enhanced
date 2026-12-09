#!/usr/bin/env python3
"""Check PATH-3's explicit environment contract without disclosing environment values.

Static checks operate on every Compose file before profile selection or merging,
matching Compose's interpolation order. Runtime checks inspect only the supplied
process environment: this tool never sources .env files, invokes Docker, changes
infrastructure, generates credentials, or establishes runtime certification.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

try:
    from .compose_yaml import DataLoader
except ImportError:  # Direct execution or loading the script by its file path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from compose_yaml import DataLoader

ROOT = Path(__file__).resolve().parents[2]
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SHA = re.compile(r"[0-9a-f]{40}")
EDGE_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,}")
IMAGE_DIGEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}")
PROJECT = re.compile(r"path3-[a-z0-9][a-z0-9_-]{7,63}")
BUILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
JOBS = ("runtime-producer", "trusted-signer")
OPERATORS = (":?", ":-", ":+", "?", "-", "+")


@dataclass(frozen=True)
class Reference:
    name: str
    operator: str
    conditions: tuple[tuple[str, str], ...] = ()


def _close_brace(text: str, start: int) -> int:
    depth = 1
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError("unterminated_interpolation")


def scan_interpolations(text: str, conditions: tuple[tuple[str, str], ...] = ()) -> list[Reference]:
    """Parse Compose substitutions, preserving required/default/alternate semantics.

    Nested substitutions retain the outer condition so runtime checks do not
    require a fallback's variable when that fallback is not evaluated. Static
    binding checks intentionally include all potentially required variables.
    """
    refs: list[Reference] = []
    index = 0
    while index < len(text):
        if text[index] != "$":
            index += 1
            continue
        if text.startswith("$$", index):
            index += 2
            continue
        if text.startswith("${", index):
            end = _close_brace(text, index + 2)
            token = text[index + 2 : end]
            match = NAME.match(token)
            if not match:
                raise ValueError("invalid_interpolation")
            name, rest = match.group(), token[match.end() :]
            if not rest:
                refs.append(Reference(name, "", conditions))
            else:
                operator = next((op for op in OPERATORS if rest.startswith(op)), None)
                if operator is None:
                    raise ValueError("invalid_interpolation")
                refs.append(Reference(name, operator, conditions))
                refs.extend(
                    scan_interpolations(rest[len(operator) :], conditions + ((name, operator),))
                )
            index = end + 1
            continue
        match = NAME.match(text, index + 1)
        if match:
            refs.append(Reference(match.group(), "", conditions))
            index = match.end()
        else:
            index += 1
    return refs


def _scalars(value: Any, ancestry: frozenset[int] = frozenset()):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (Mapping, list)):
        if id(value) in ancestry:
            raise ValueError("cyclic_yaml_alias")
        children = value.values() if isinstance(value, Mapping) else value
        for child in children:
            yield from _scalars(child, ancestry | {id(value)})


def _condition_active(name: str, operator: str, environment: Mapping[str, str]) -> bool:
    present, nonempty = name in environment, bool(environment.get(name, ""))
    if operator in (":-", ":?"):
        return not nonempty
    if operator in ("-", "?"):
        return not present
    if operator == ":+":
        return present and nonempty
    if operator == "+":
        return present
    return False


def _expression(binding: Mapping[str, Any]) -> str | None:
    source = binding.get("source")
    if source in ("secrets", "vars"):
        name = binding.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            return None
        return "${{ " + source + "." + name + " }}"
    if source in ("github", "inputs", "derived"):
        expression = binding.get("expression")
        return expression if isinstance(expression, str) and expression else None
    return None


def _environment_name(value: Any) -> Any:
    return value.get("name") if isinstance(value, Mapping) else value


def _needs(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return set(value)
    return set()


def evaluate(
    compose_documents: Sequence[Any],
    workflow: Any,
    contract: Any,
    *,
    mode: str = "static",
    environment: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return only non-secret names, counts and fixed diagnostic codes."""
    errors: list[dict[str, str]] = []

    def error(code: str, variable: str | None = None, related: str | None = None):
        item = {"code": code}
        if variable is not None and NAME.fullmatch(variable):
            item["variable"] = variable
        if related is not None and NAME.fullmatch(related):
            item["related_variable"] = related
        if item not in errors:
            errors.append(item)

    refs: list[Reference] = []
    for document in compose_documents:
        if not isinstance(document, Mapping) or not isinstance(document.get("services"), Mapping):
            error("compose_document_invalid")
            continue
        try:
            for scalar in _scalars(document):
                refs.extend(scan_interpolations(scalar))
        except (ValueError, RecursionError):
            error("compose_interpolation_invalid")
    required = {ref.name for ref in refs if ref.operator in ("?", ":?")}
    variables = {ref.name for ref in refs}
    report: dict[str, Any] = {
        "schema_version": 1,
        "mode": mode if mode in ("static", "runtime") else "invalid",
        "compose_required_count": len(required),
        "compose_variable_count": len(variables),
        "compose_required_variables": sorted(required),
        "compose_missing_bindings": [],
        "errors": errors,
        "runtime_verified": False,
        "production_certified": False,
    }
    if mode not in ("static", "runtime"):
        error("mode_invalid")
    if not isinstance(contract, Mapping) or contract.get("schema_version") != 1:
        error("contract_invalid")
        report["status"] = "BLOCKED"
        return report
    bindings = contract.get("required_bindings")
    optional = contract.get("optional_bindings", {})
    extras = contract.get("extra_required")
    aliases = contract.get("retired_aliases")
    evidence_keys = contract.get("evidence_keys")
    allowed_envs = contract.get("allowed_sahool_env")
    if (
        not isinstance(bindings, Mapping)
        or not isinstance(optional, Mapping)
        or not isinstance(extras, list)
        or not isinstance(aliases, list)
        or not isinstance(evidence_keys, list)
        or not isinstance(allowed_envs, list)
        or not allowed_envs
        or any(
            not isinstance(n, str) or not NAME.fullmatch(n)
            for n in [*bindings, *optional, *extras, *aliases, *evidence_keys]
        )
        or any(
            not isinstance(v, Mapping) or _expression(v) is None
            for v in [*bindings.values(), *optional.values()]
        )
        or any(not isinstance(v, str) or not v for v in allowed_envs)
        or not isinstance(contract.get("environment_id"), str)
        or not contract.get("environment_id")
        or not isinstance(contract.get("signer_environment_id"), str)
        or not contract.get("signer_environment_id")
        or not isinstance(contract.get("signer_runner"), str)
        or not contract.get("signer_runner")
        or set(evidence_keys) != {"PATH3_ATTESTATION_KEY", "SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY"}
    ):
        error("contract_invalid")
        report["status"] = "BLOCKED"
        return report
    expected_names = required | set(extras)
    report["workflow_required_binding_count"] = len(bindings)
    for name in sorted(expected_names - set(bindings)):
        error("contract_missing_required", name)
    for name in sorted(set(bindings) - expected_names):
        error("contract_stale_required", name)
    for name in sorted(set(optional) & set(bindings)):
        error("contract_duplicate_binding", name)
    for name in evidence_keys:
        if name not in bindings:
            error("contract_missing_evidence_key", name)

    jobs = workflow.get("jobs", {}) if isinstance(workflow, Mapping) else {}
    producer = jobs.get("runtime-producer", {}) if isinstance(jobs, Mapping) else {}
    signer = jobs.get("trusted-signer", {}) if isinstance(jobs, Mapping) else {}
    if (
        not isinstance(producer, Mapping)
        or not producer
        or not isinstance(signer, Mapping)
        or not signer
    ):
        error("workflow_jobs_invalid")
        report["status"] = "BLOCKED"
        return report
    producer_env = producer.get("env", {})
    if not isinstance(producer_env, Mapping):
        error("producer_env_invalid")
        producer_env = {}
    report["compose_missing_bindings"] = sorted(required - set(producer_env))
    for name in sorted(expected_names):
        if name not in producer_env:
            error("producer_binding_missing", name)
        elif name in bindings and producer_env[name] != _expression(bindings[name]):
            error("producer_binding_mismatch", name)
    for name, binding in optional.items():
        if name in producer_env and producer_env[name] != _expression(binding):
            error("producer_binding_mismatch", name)
    for name in aliases:
        if name in producer_env:
            error("retired_alias_present", name)

    top_permissions = workflow.get("permissions", {})
    producer_permissions = producer.get("permissions", top_permissions)
    if producer_permissions == "write-all" or not isinstance(producer_permissions, (str, Mapping)):
        error("producer_signing_permission_forbidden")
    elif isinstance(producer_permissions, Mapping) and any(
        producer_permissions.get(scope) == "write" for scope in ("id-token", "attestations")
    ):
        error("producer_signing_permission_forbidden")
    if _environment_name(producer.get("environment")) != contract["environment_id"]:
        error("producer_environment_mismatch")
    signer_env_name = _environment_name(signer.get("environment"))
    if (
        signer_env_name != contract["signer_environment_id"]
        or signer_env_name == contract["environment_id"]
    ):
        error("signer_environment_not_independent")
    if (
        signer.get("runs-on") != contract["signer_runner"]
        or "self-hosted" in contract["signer_runner"]
    ):
        error("signer_runner_not_independent")
    signer_permissions = signer.get("permissions", top_permissions)
    if not isinstance(signer_permissions, Mapping) or any(
        signer_permissions.get(scope) != "write" for scope in ("id-token", "attestations")
    ):
        error("signer_permissions_invalid")
    if "verify-images" not in _needs(producer.get("needs")):
        error("producer_image_verification_dependency_missing")
    if "runtime-producer" not in _needs(signer.get("needs")):
        error("signer_producer_dependency_missing")
    secret_names = {name for name, binding in bindings.items() if binding["source"] == "secrets"}
    for step in producer.get("steps", []):
        if not isinstance(step, Mapping):
            continue
        step_env = step.get("env", {})
        if isinstance(step_env, Mapping):
            for name in sorted(set(step_env) & (set(bindings) | set(optional))):
                error("producer_step_env_override", name)
    signer_envs = [workflow.get("env", {}), signer.get("env", {})]
    signer_envs.extend(
        step.get("env", {}) for step in signer.get("steps", []) if isinstance(step, Mapping)
    )
    for signer_env in signer_envs:
        if not isinstance(signer_env, Mapping):
            error("signer_env_invalid")
            continue
        for name in sorted(set(signer_env) & secret_names):
            error("signer_runtime_secret_exposure", name)
        for value in signer_env.values():
            if isinstance(value, str):
                for name in secret_names:
                    if re.search(r"secrets\s*\.\s*" + re.escape(name) + r"\b", value):
                        error("signer_runtime_secret_exposure", name)

    if mode == "runtime":
        current = environment if environment is not None else os.environ
        if not isinstance(current, Mapping):
            error("runtime_environment_invalid")
            current = {}
        invalid_values = {
            name
            for name in expected_names
            if name in current and not isinstance(current[name], str)
        }
        for name in sorted(invalid_values):
            error("runtime_value_type_invalid", name)
        safe = {
            name: value
            for name, value in current.items()
            if isinstance(name, str) and isinstance(value, str)
        }
        for ref in refs:
            if ref.operator not in ("?", ":?") or not all(
                _condition_active(name, op, safe) for name, op in ref.conditions
            ):
                continue
            if ref.name not in safe:
                error("required_value_unset", ref.name)
            elif ref.operator == ":?" and safe[ref.name] == "":
                error("required_value_empty", ref.name)
        for name in extras:
            if name not in safe:
                error("required_value_unset", name)
            elif not safe[name].strip():
                error("required_value_empty", name)
        tested = safe.get("TESTED_SHA", "")
        if not SHA.fullmatch(tested):
            error("tested_sha_invalid", "TESTED_SHA")
        if "GITHUB_SHA" in safe and safe["GITHUB_SHA"] != tested:
            error("tested_sha_mismatch", "TESTED_SHA")
        if not BUILD_ID.fullmatch(safe.get("SAHOOL_BUILD_ID", "")):
            error("build_id_invalid", "SAHOOL_BUILD_ID")
        if safe.get("ENVIRONMENT_ID") != contract["environment_id"]:
            error("runtime_environment_mismatch", "ENVIRONMENT_ID")
        if safe.get("SAHOOL_ENV") not in allowed_envs:
            error("sahool_environment_not_explicit", "SAHOOL_ENV")
        project = safe.get("COMPOSE_PROJECT_NAME", "")
        if not PROJECT.fullmatch(project):
            error("project_scope_invalid", "COMPOSE_PROJECT_NAME")
        if "GITHUB_RUN_ID" in safe or "GITHUB_RUN_ATTEMPT" in safe:
            run, attempt = safe.get("GITHUB_RUN_ID", ""), safe.get("GITHUB_RUN_ATTEMPT", "")
            if (
                not run.isdecimal()
                or not attempt.isdecimal()
                or project != f"path3-{run}-{attempt}"
            ):
                error("project_run_scope_mismatch", "COMPOSE_PROJECT_NAME")
            if safe.get("SAHOOL_BUILD_ID") != f"gha-path3-{run}-{attempt}":
                error("build_run_scope_mismatch", "SAHOOL_BUILD_ID")
        if not EDGE_TOKEN.fullmatch(safe.get("PLATFORM_EDGE_TOKEN", "")):
            error("platform_edge_token_invalid", "PLATFORM_EDGE_TOKEN")
        # These are explicit requirements in docker-compose.v9.yml. They do not
        # establish registry provenance or replace service-level validation.
        if "ZLMEDIAKIT_IMAGE" in bindings and not IMAGE_DIGEST.fullmatch(
            safe.get("ZLMEDIAKIT_IMAGE", "")
        ):
            error("zlmediakit_image_not_digest_pinned", "ZLMEDIAKIT_IMAGE")
        if "JWT_SECRET" in bindings and (
            len(safe.get("JWT_SECRET", "")) < 32 or not safe.get("JWT_SECRET", "").strip()
        ):
            error("jwt_secret_too_short", "JWT_SECRET")
        for key in evidence_keys:
            value = safe.get(key, "")
            if len(value) < 32 or not value.strip():
                error("evidence_key_invalid", key)
            if value:
                for other in sorted(secret_names - {key}):
                    if other in safe and safe[other] == value:
                        error("evidence_key_reuse", key, other)

    errors.sort(
        key=lambda item: (item["code"], item.get("variable", ""), item.get("related_variable", ""))
    )
    report["status"] = "BLOCKED" if errors else "PASS"
    return report


def evaluate_texts(
    compose_texts: Sequence[str], workflow_text: str, contract: Any, **kwargs
) -> dict[str, Any]:
    """Parsing wrapper whose failure output never includes document contents."""
    try:
        composes = [yaml.load(text, Loader=DataLoader) for text in compose_texts]
        workflow = yaml.load(workflow_text, Loader=DataLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        return {
            "schema_version": 1,
            "status": "BLOCKED",
            "mode": kwargs.get("mode", "static"),
            "errors": [{"code": "input_yaml_invalid"}],
            "runtime_verified": False,
            "production_certified": False,
        }
    return evaluate(composes, workflow, contract, **kwargs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("static", "runtime"), default="static")
    parser.add_argument("--compose-file", action="append", type=Path, dest="compose_files")
    parser.add_argument(
        "--workflow", type=Path, default=ROOT / ".github/workflows/path3-runtime-verification.yml"
    )
    parser.add_argument(
        "--contract",
        type=Path,
        default=ROOT / "runtime-verification/path3_environment_contract.json",
    )
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    try:
        texts = [
            path.read_text(encoding="utf-8")
            for path in (args.compose_files or [ROOT / "docker-compose.v9.yml"])
        ]
        workflow = args.workflow.read_text(encoding="utf-8")
        contract = json.loads(args.contract.read_text(encoding="utf-8"))
        report = evaluate_texts(texts, workflow, contract, mode=args.mode)
    except (OSError, UnicodeError, json.JSONDecodeError):
        report = {
            "schema_version": 1,
            "status": "BLOCKED",
            "mode": args.mode,
            "errors": [{"code": "input_unreadable"}],
            "runtime_verified": False,
            "production_certified": False,
        }
    if args.report:
        try:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(
                json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        except OSError:
            print("PATH3_PREFLIGHT_BLOCKED report_write_failed", file=sys.stderr)
            return 2
    print(
        f"PATH3_PREFLIGHT_{report['status']} mode={args.mode} "
        f"required={report.get('compose_required_count', 0)} "
        f"missing_bindings={len(report.get('compose_missing_bindings', []))} "
        f"errors={len(report['errors'])}"
    )
    for issue in report["errors"]:
        suffix = " ".join(issue.get(key, "") for key in ("variable", "related_variable")).strip()
        print(issue["code"] + (f": {suffix}" if suffix else ""))
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
