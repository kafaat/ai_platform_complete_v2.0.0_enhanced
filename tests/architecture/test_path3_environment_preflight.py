"""Regression tests for the explicit PATH-3 environment and signer boundary."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "path3_environment_preflight_under_test", ROOT / "scripts/ci/path3_environment_preflight.py"
)
guard = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = guard
SPEC.loader.exec_module(guard)

BASE_COMPOSE = """
services:
  app:
    image: example.invalid/path3-fixture:1
    environment:
      APP_TOKEN: ${APP_TOKEN:?required}
      PLATFORM_EDGE_TOKEN: ${PLATFORM_EDGE_TOKEN:?required}
      TESTED_SHA: ${TESTED_SHA:?required}
      SAHOOL_BUILD_ID: ${SAHOOL_BUILD_ID:?required}
"""


@pytest.fixture
def contract():
    value = json.loads(
        (ROOT / "runtime-verification/path3_environment_contract.json").read_text(encoding="utf-8")
    )
    names = {
        "APP_TOKEN",
        "PLATFORM_EDGE_TOKEN",
        "TESTED_SHA",
        "SAHOOL_BUILD_ID",
        *value["extra_required"],
    }
    value["required_bindings"] = {
        key: row for key, row in value["required_bindings"].items() if key in names
    }
    value["required_bindings"]["APP_TOKEN"] = {"source": "secrets", "name": "APP_TOKEN"}
    return value


@pytest.fixture
def workflow(contract):
    env = {
        name: row.get("expression", "${{ " + row["source"] + "." + row.get("name", name) + " }}")
        for name, row in contract["required_bindings"].items()
    }
    return {
        "permissions": {"contents": "read"},
        "jobs": {
            "verify-images": {"runs-on": "ubuntu-24.04"},
            "runtime-producer": {
                "needs": "verify-images",
                "runs-on": ["self-hosted", "linux", "docker", "sahool-path3-trusted"],
                "environment": "staging-pg16",
                "permissions": {"contents": "read", "actions": "read", "packages": "read"},
                "env": env,
                "steps": [],
            },
            "trusted-signer": {
                "needs": "runtime-producer",
                "runs-on": "ubuntu-24.04",
                "environment": "staging-pg16-attestation",
                "permissions": {"contents": "read", "id-token": "write", "attestations": "write"},
                "steps": [],
            },
        },
    }


@pytest.fixture
def environment():
    return {
        "APP_TOKEN": "synthetic-app-token-unique-00000000000000",
        "PLATFORM_EDGE_TOKEN": "synthetic_edge_token_0000000000000000",
        "TESTED_SHA": "a" * 40,
        "SAHOOL_BUILD_ID": "gha-path3-123456789-1",
        "ENVIRONMENT_ID": "staging-pg16",
        "SAHOOL_ENV": "staging",
        "COMPOSE_PROJECT_NAME": "path3-123456789-1",
        "PATH3_ATTESTATION_KEY": "synthetic-path3-evidence-key-0000000000",
        "SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY": "synthetic-functional-evidence-key-11111111",
        "SAHOOL_PLATFORM_PROBE_JWT": "synthetic-platform-probe-fixture-only",
    }


def evaluate(workflow, contract, text=BASE_COMPOSE, **kwargs):
    return guard.evaluate_texts([text], yaml.safe_dump(workflow), contract, **kwargs)


def codes(report):
    return {row["code"] for row in report["errors"]}


def declare(name, workflow, contract):
    contract["required_bindings"][name] = {"source": "secrets", "name": name}
    workflow["jobs"]["runtime-producer"]["env"][name] = "${{ secrets." + name + " }}"


def test_complete_static_contract_passes_without_environment_values(
    workflow, contract, monkeypatch
):
    monkeypatch.setenv("TESTED_SHA", "NOT-A-SOURCE-SHA")
    report = evaluate(workflow, contract)
    assert report["status"] == "PASS"
    assert report["compose_required_count"] == 4
    assert report["runtime_verified"] is False
    assert report["production_certified"] is False


def test_complete_runtime_fixture_passes(workflow, contract, environment):
    assert evaluate(workflow, contract, mode="runtime", environment=environment)["status"] == "PASS"


def test_missing_canonical_binding_is_not_supplied_by_legacy_alias(workflow, contract):
    env = workflow["jobs"]["runtime-producer"]["env"]
    env.pop("APP_TOKEN")
    env["JWT_SECRET_KEY"] = "${{ secrets.JWT_SECRET_KEY }}"
    report = evaluate(workflow, contract)
    assert report["compose_missing_bindings"] == ["APP_TOKEN"]
    assert {"producer_binding_missing", "retired_alias_present"} <= codes(report)


def test_shared_role_secret_alias_is_rejected(workflow, contract):
    workflow["jobs"]["runtime-producer"]["env"]["APP_TOKEN"] = "${{ secrets.REDIS_PASSWORD }}"
    assert "producer_binding_mismatch" in codes(evaluate(workflow, contract))


def test_new_required_variable_must_update_contract_even_if_workflow_has_binding(
    workflow, contract
):
    text = BASE_COMPOSE + "      NEW_SECRET: ${NEW_SECRET:?required}\n"
    workflow["jobs"]["runtime-producer"]["env"]["NEW_SECRET"] = "${{ secrets.NEW_SECRET }}"
    report = evaluate(workflow, contract, text)
    assert "contract_missing_required" in codes(report)
    assert report["compose_missing_bindings"] == []


def test_removed_required_variable_reveals_stale_contract(workflow, contract):
    text = BASE_COMPOSE.replace("      APP_TOKEN: ${APP_TOKEN:?required}\n", "")
    assert "contract_stale_required" in codes(evaluate(workflow, contract, text))


def test_comments_and_double_dollar_are_not_dependencies(workflow, contract):
    text = (
        BASE_COMPOSE
        + "      ESCAPED: '$${NOT_A_SECRET:?not evaluated}'\n# ${COMMENT_ONLY:?ignored}\n"
    )
    report = evaluate(workflow, contract, text)
    assert report["status"] == "PASS"
    assert report["compose_required_count"] == 4
    assert "NOT_A_SECRET" not in report["compose_required_variables"]


def test_scan_handles_bare_default_alternate_and_dollar_parity():
    refs = guard.scan_interpolations("$A ${B} ${C:-d} ${D-d} ${E:+x} ${F+x} $$G $$${H:?x}")
    assert [(row.name, row.operator) for row in refs] == [
        ("A", ""),
        ("B", ""),
        ("C", ":-"),
        ("D", "-"),
        ("E", ":+"),
        ("F", "+"),
        ("H", ":?"),
    ]


@pytest.mark.parametrize("operator,empty_allowed", [("?", True), (":?", False)])
def test_empty_vs_unset_required_semantics(
    workflow, contract, environment, operator, empty_allowed
):
    declare("VALUE", workflow, contract)
    text = BASE_COMPOSE + "      VALUE: ${VALUE" + operator + "required}\n"
    environment["VALUE"] = ""
    report = evaluate(workflow, contract, text, mode="runtime", environment=environment)
    assert (report["status"] == "PASS") is empty_allowed
    if not empty_allowed:
        assert "required_value_empty" in codes(report)
    del environment["VALUE"]
    assert "required_value_unset" in codes(
        evaluate(workflow, contract, text, mode="runtime", environment=environment)
    )


@pytest.mark.parametrize(
    "operator,outer,needs_inner",
    [
        (":-", "ok", False),
        (":-", "", True),
        ("-", "", False),
        (":+", "ok", True),
        (":+", "", False),
        ("+", "", True),
    ],
)
def test_nested_default_and_alternate_require_only_evaluated_branch(
    workflow, contract, environment, operator, outer, needs_inner
):
    declare("INNER", workflow, contract)
    text = BASE_COMPOSE + "      NESTED: ${OUTER" + operator + "${INNER:?required}}\n"
    environment["OUTER"] = outer
    report = evaluate(workflow, contract, text, mode="runtime", environment=environment)
    assert ("required_value_unset" in codes(report)) is needs_inner
    assert (report["status"] == "PASS") is (not needs_inner)


def test_disabled_profile_does_not_hide_compose_interpolation_requirement(
    workflow, contract, environment
):
    text = (
        BASE_COMPOSE
        + "  optional:\n    profiles: [disabled]\n    image: '${PROFILE_IMAGE:?still required by Compose}'\n"
    )
    report = evaluate(workflow, contract, text, mode="runtime", environment=environment)
    assert "PROFILE_IMAGE" in report["compose_missing_bindings"]
    assert {"code": "required_value_unset", "variable": "PROFILE_IMAGE"} in report["errors"]


def test_reset_overlay_is_supported_and_does_not_skip_base_interpolation(workflow, contract):
    text = BASE_COMPOSE + "      OLD: ${OLD:?required before merge}\n"
    overlay = "services:\n  app:\n    environment: !reset null\n    image: !override example.invalid/new:1\n"
    report = guard.evaluate_texts([text, overlay], yaml.safe_dump(workflow), contract)
    assert "input_yaml_invalid" not in codes(report)
    assert "OLD" in report["compose_missing_bindings"]


@pytest.mark.parametrize(
    "text", ["services: !untrusted x", "services: {}\nservices: {}", "services: &x {app: *x}"]
)
def test_unsafe_duplicate_or_cyclic_yaml_fails_closed(workflow, contract, text):
    report = evaluate(workflow, contract, text)
    assert report["status"] == "BLOCKED"
    assert codes(report) & {"input_yaml_invalid", "compose_interpolation_invalid"}


def test_values_are_absent_from_runtime_report_even_when_reused_or_malformed(
    workflow, contract, environment
):
    sentinel = "PRIVATE-DO-NOT-EMIT-" + "z" * 40
    environment["APP_TOKEN"] = sentinel
    environment["PATH3_ATTESTATION_KEY"] = sentinel
    environment["TESTED_SHA"] = sentinel
    report = evaluate(workflow, contract, mode="runtime", environment=environment)
    assert {"evidence_key_reuse", "tested_sha_invalid"} <= codes(report)
    assert sentinel not in json.dumps(report)
    assert "sha256" not in json.dumps(report)


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("TESTED_SHA", "bad", "tested_sha_invalid"),
        ("GITHUB_SHA", "b" * 40, "tested_sha_mismatch"),
        ("ENVIRONMENT_ID", "production", "runtime_environment_mismatch"),
        ("SAHOOL_ENV", "development", "sahool_environment_not_explicit"),
        ("SAHOOL_ENV", "test", "sahool_environment_not_explicit"),
        ("COMPOSE_PROJECT_NAME", "sahool", "project_scope_invalid"),
        ("PLATFORM_EDGE_TOKEN", "bad token", "platform_edge_token_invalid"),
        ("PATH3_ATTESTATION_KEY", "short", "evidence_key_invalid"),
        ("SAHOOL_BUILD_ID", "", "build_id_invalid"),
    ],
)
def test_runtime_identity_environment_and_key_policy(
    workflow, contract, environment, field, value, expected
):
    environment[field] = value
    assert expected in codes(evaluate(workflow, contract, mode="runtime", environment=environment))


def test_github_run_scoping_matches_project_and_build(workflow, contract, environment):
    environment.update(GITHUB_RUN_ID="123456789", GITHUB_RUN_ATTEMPT="1")
    assert evaluate(workflow, contract, mode="runtime", environment=environment)["status"] == "PASS"
    environment["GITHUB_RUN_ATTEMPT"] = "2"
    assert {"project_run_scope_mismatch", "build_run_scope_mismatch"} <= codes(
        evaluate(workflow, contract, mode="runtime", environment=environment)
    )


def test_independent_hmac_keys_cannot_be_reused(workflow, contract, environment):
    environment["PATH3_ATTESTATION_KEY"] = environment["SAHOOL_RUNTIME_EVIDENCE_HMAC_KEY"]
    report = evaluate(workflow, contract, mode="runtime", environment=environment)
    assert "evidence_key_reuse" in codes(report)


@pytest.mark.parametrize(
    "value,valid",
    [
        ("zlmediakit/zlmediakit@sha256:" + "a" * 64, True),
        ("zlmediakit/zlmediakit:master", False),
        ("zlmediakit/zlmediakit@sha256:" + "a" * 63, False),
        ("zlmediakit/zlmediakit@sha256:" + "a" * 64 + "\n", False),
    ],
)
def test_zlmediakit_requires_digest_as_documented_in_compose(
    workflow, contract, environment, value, valid
):
    declare("ZLMEDIAKIT_IMAGE", workflow, contract)
    text = BASE_COMPOSE + "      MEDIA: ${ZLMEDIAKIT_IMAGE:?digest required}\n"
    environment["ZLMEDIAKIT_IMAGE"] = value
    report = evaluate(workflow, contract, text, mode="runtime", environment=environment)
    assert (report["status"] == "PASS") is valid
    assert ("zlmediakit_image_not_digest_pinned" in codes(report)) is (not valid)


@pytest.mark.parametrize("value,valid", [("s" * 32, True), ("s" * 31, False), (" " * 40, False)])
def test_jwt_minimum_length_is_enforced_from_compose_contract(
    workflow, contract, environment, value, valid
):
    declare("JWT_SECRET", workflow, contract)
    text = BASE_COMPOSE + "      JWT: ${JWT_SECRET:?min 32 chars}\n"
    environment["JWT_SECRET"] = value
    report = evaluate(workflow, contract, text, mode="runtime", environment=environment)
    assert (report["status"] == "PASS") is valid
    assert ("jwt_secret_too_short" in codes(report)) is (not valid)


@pytest.mark.parametrize(
    "permissions", [{"id-token": "write"}, {"attestations": "write"}, "write-all"]
)
def test_producer_cannot_acquire_signer_permissions(workflow, contract, permissions):
    workflow["jobs"]["runtime-producer"]["permissions"] = permissions
    assert "producer_signing_permission_forbidden" in codes(evaluate(workflow, contract))


def test_inherited_write_all_is_also_rejected(workflow, contract):
    workflow["permissions"] = "write-all"
    workflow["jobs"]["runtime-producer"].pop("permissions")
    assert "producer_signing_permission_forbidden" in codes(evaluate(workflow, contract))


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("environment", "staging-pg16", "signer_environment_not_independent"),
        ("runs-on", ["self-hosted", "linux"], "signer_runner_not_independent"),
        ("needs", "verify-images", "signer_producer_dependency_missing"),
        ("permissions", {"contents": "read"}, "signer_permissions_invalid"),
    ],
)
def test_signer_boundary_is_preserved(workflow, contract, field, value, expected):
    workflow["jobs"]["trusted-signer"][field] = value
    assert expected in codes(evaluate(workflow, contract))


def test_signer_cannot_inherit_runtime_secret(workflow, contract):
    workflow["env"] = {"RELABELED": "${{ secrets.APP_TOKEN }}"}
    assert "signer_runtime_secret_exposure" in codes(evaluate(workflow, contract))


def test_producer_step_override_cannot_silently_change_contract(workflow, contract):
    workflow["jobs"]["runtime-producer"]["steps"] = [
        {"env": {"APP_TOKEN": "${{ secrets.OTHER }}"}, "run": "true"}
    ]
    assert "producer_step_env_override" in codes(evaluate(workflow, contract))


def test_optional_binding_is_validated_when_present(workflow, contract):
    env = workflow["jobs"]["runtime-producer"]["env"]
    env["DOMAIN"] = "${{ vars.DOMAIN }}"
    assert evaluate(workflow, contract)["status"] == "PASS"
    env["DOMAIN"] = "example.invalid"
    assert "producer_binding_mismatch" in codes(evaluate(workflow, contract))


def test_invalid_contract_is_reported_without_echoing_content(workflow, contract):
    sentinel = "PRIVATE-CONTRACT-CONTENT"
    contract["required_bindings"]["APP_TOKEN"] = {"source": sentinel}
    report = evaluate(workflow, contract)
    assert codes(report) == {"contract_invalid"}
    assert sentinel not in json.dumps(report)


def test_cli_report_contains_no_values_and_returns_nonzero(
    workflow, contract, environment, tmp_path, monkeypatch, capsys
):
    compose = tmp_path / "compose.yml"
    flow = tmp_path / "workflow.yml"
    spec = tmp_path / "contract.json"
    output = tmp_path / "report.json"
    compose.write_text(BASE_COMPOSE, encoding="utf-8")
    flow.write_text(yaml.safe_dump(workflow), encoding="utf-8")
    spec.write_text(json.dumps(contract), encoding="utf-8")
    sentinel = "PRIVATE-CLI-CONTENT-" + "x" * 40
    monkeypatch.setattr(guard.os, "environ", {**environment, "TESTED_SHA": sentinel})
    assert (
        guard.main(
            [
                "--mode",
                "runtime",
                "--compose-file",
                str(compose),
                "--workflow",
                str(flow),
                "--contract",
                str(spec),
                "--report",
                str(output),
            ]
        )
        == 2
    )
    assert sentinel not in output.read_text(encoding="utf-8")
    assert sentinel not in capsys.readouterr().out
    assert json.loads(output.read_text(encoding="utf-8"))["status"] == "BLOCKED"


def test_read_failure_is_sanitized(tmp_path, capsys):
    path = tmp_path / "SENSITIVE-FILENAME"
    assert guard.main(["--compose-file", str(path)]) == 2
    output = capsys.readouterr().out
    assert "input_unreadable" in output
    assert str(path) not in output
