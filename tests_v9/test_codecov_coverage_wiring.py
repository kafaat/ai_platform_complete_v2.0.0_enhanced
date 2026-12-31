"""Test independent coverage uploads and Git-root path preservation."""

from __future__ import annotations

import re
import runpy
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from copy import deepcopy
from pathlib import Path

import coverage
import pytest
import yaml

from scripts.ci.codecov_coverage_guard import CoveragePathError, validate_report

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
JOBS = CI_WORKFLOW["jobs"]
ACTION = "codecov/codecov-action@303a32d7a59b442fa8d48b6a1cc6825c09c847a5"
RASTER_EVIDENCE_UPLOAD = {
    "name": "Preserve raster PostgreSQL certification evidence",
    "if": "always()",
    "uses": "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
    "with": {
        "name": "raster-live-pg-${{ github.run_id }}-${{ github.run_attempt }}",
        "path": "${{ runner.temp }}/raster-live-pg/",
        "if-no-files-found": "error",
        "retention-days": 14,
    },
}


LATE = "integration-certifications-late"
_REPORTING_JOBS = (
    "unit-tests-report",
    "platform-unit-tests",
    "decision-service-tests",
    "decision-033-pg16-proof",
    "integration-tests",
    "integration-general",
    "raster-service-tests",
)


def _upload(job):
    steps = [step for step in JOBS[job]["steps"] if step.get("uses") == ACTION]
    assert len(steps) == 1
    return steps[0]["with"]


@pytest.mark.parametrize(
    ("job", "flag", "report"),
    [
        ("unit-tests-report", "unit-tests", "coverage-unit.xml"),
        ("platform-unit-tests", "platform-unit-tests", "coverage-platform.xml"),
        (
            "decision-service-tests",
            "decision-service-tests",
            "coverage-decision-service.xml",
        ),
        ("integration-tests", "integration-auth", "coverage-integration-auth.xml"),
        (LATE, "integration-late", "coverage-integration-late.xml"),
        ("integration-general", "integration-general", "coverage-integration-general.xml"),
        ("raster-service-tests", "raster-service-tests", "coverage-raster-service.xml"),
        (
            "decision-033-pg16-proof",
            "decision-033-pg16",
            "coverage-decision-033-pg16.xml",
        ),
    ],
)
def test_separate_uploads_without_report_autodiscovery(job, flag, report):
    options = _upload(job)
    assert options["files"] == report
    assert options["flags"] == flag
    assert options["disable_search"] is True
    assert options["fail_ci_if_error"] is False


def test_platform_keeps_its_api_and_core_sources():
    commands = [step.get("run", "") for step in JOBS["platform-unit-tests"]["steps"]]
    assert any("--cov=api --cov=core" in text for text in commands)
    assert any(
        "--data-file=services/sahool-platform/.coverage" in text
        and "--include=services/sahool-platform/api/*,services/sahool-platform/core/*" in text
        for text in commands
    )
    assert any("codecov_coverage_guard.py" in text for text in commands)
    assert any("--rcfile=services/sahool-platform/.coveragerc" in text for text in commands)


def test_decision_job_aggregates_existing_real_pg_tests():
    job = JOBS["decision-service-tests"]
    assert "--cov-append" in job["env"]["PYTEST_ADDOPTS"]
    assert "--cov-report=" in job["env"]["PYTEST_ADDOPTS"]
    assert ".coverage.decision-service" in job["env"]["COVERAGE_FILE"]
    assert "--cov-config=" in job["env"]["PYTEST_ADDOPTS"]
    assert "services/decision-service/.coveragerc" in job["env"]["PYTEST_ADDOPTS"]
    commands = [step.get("run", "") for step in job["steps"]]
    assert any('"pytest-cov>=5.0.0"' in text for text in commands)
    assert any("tests/test_ac1_agronomic_context.py" in text for text in commands)
    assert any("tests/test_agronomic_lineage_integrity.py" in text for text in commands)
    assert any("--data-file=.coverage.decision-service" in text for text in commands)
    assert any("--rcfile=services/decision-service/.coveragerc" in text for text in commands)
    assert any("--forbid-prefix services/decision-service/tests" in text for text in commands)


def test_live_pg16_decision_writers_upload_their_coverage():
    """persistence.py's live writers run only in decision-033-pg16-proof (real PG16).

    Without this upload Codecov sees those lines as unhit, whatever the live job proves.
    """
    steps = JOBS["decision-033-pg16-proof"]["steps"]
    runs = [s.get("run") or "" for s in steps]
    proof = next(i for i, r in enumerate(runs) if "tests/test_migration_033_pg16.py" in r)
    export = next(i for i, r in enumerate(runs) if "-o coverage-decision-033-pg16.xml" in r)
    guard = next(i for i, r in enumerate(runs) if "--report coverage-decision-033-pg16.xml" in r)
    upload = next(i for i, s in enumerate(steps) if s.get("uses") == ACTION)
    assert proof < export < guard < upload
    assert ".coverage.decision-033-pg16" in steps[proof]["env"]["COVERAGE_FILE"]
    words = runs[proof].split()
    assert "--cov-report=" in words
    assert "--cov=${{ github.workspace }}/services/decision-service" in runs[proof]
    assert "services/decision-service/.coveragerc" in runs[proof]
    assert not any(w.startswith("--cov-fail-under") for w in words), "no floor on live lanes"
    assert "--data-file=.coverage.decision-033-pg16" in runs[export]
    assert "--rcfile=services/decision-service/.coveragerc" in runs[export]
    assert "--forbid-prefix services/decision-service/tests" in runs[guard]
    assert "--require-file services/decision-service/persistence.py" in runs[guard]
    assert any('"pytest-cov>=5.0.0"' in r for r in runs)


def test_the_live_bootstrap_job_uploads_its_coverage():
    """The live side of field bootstrap runs in one job only, in a workflow of its own.

    It sent no report, and Codecov counted hundreds of tested lines as unhit."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/m4-bootstrap-pg16.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["restricted-pg16"]
    data = job["env"]["COVERAGE_FILE"]
    assert data == "${{ github.workspace }}/.coverage.m4-bootstrap-pg16"
    steps = job["steps"]
    runs = [s.get("run") or "" for s in steps]
    proofs = []
    for test, service in (
        ("tests/test_field_bootstrap_runtime.py", "sahool-platform"),
        ("test_bootstrap_admission.py", "raster-service"),
    ):
        at = next(i for i, r in enumerate(runs) if test in r.split())
        proofs.append(at)
        words = shlex.split(runs[at].replace("\\\n", " "))
        assert f"--cov=$GITHUB_WORKSPACE/services/{service}" in words
        assert "--cov-config=$GITHUB_WORKSPACE/config/coverage-live-integration.rc" in words
        assert {"--cov-append", "--cov-report="} <= set(words)
        assert "COVERAGE_FILE" not in steps[at]["env"]
    export = next(i for i, r in enumerate(runs) if "-o coverage-m4-bootstrap-pg16.xml" in r)
    guard = next(i for i, r in enumerate(runs) if "--report coverage-m4-bootstrap-pg16.xml" in r)
    (upload,) = [i for i, s in enumerate(steps) if s.get("uses") == ACTION]
    assert max(proofs) < export < guard < upload
    assert "--data-file=.coverage.m4-bootstrap-pg16" in runs[export].split()
    # Product lines only: a test file counted with them is always covered.
    assert "--omit=*/tests/*,*/test_*.py" in runs[export].split()
    # Nothing may skip the job or a step of it, or hide that one failed.
    proving = [i for i, s in enumerate(steps) if s.get("name", "").startswith("Prove ")]
    assert set(proofs) < set(proving) and len(proving) == 3
    required = [(job["env"] | steps[i]["env"]).get("M4_REQUIRE_PG16") for i in proving]
    assert [str(r) for r in required] == ["1"] * 3
    assert not {"continue-on-error", "if"} & set(job)
    for i in (*proving, export, guard):
        assert not {"continue-on-error", "if"} & set(steps[i]), steps[i]["name"]
        assert not set("|&;") & set(runs[i]), steps[i]["name"]  # as in `|| true`
    for path in (
        "services/sahool-platform/api/freshness_store.py",
        "services/raster-service/bootstrap_admission.py",
    ):
        assert f"--require-file {path}" in runs[guard]
    assert steps[upload]["with"]["files"] == "coverage-m4-bootstrap-pg16.xml"
    assert steps[upload]["with"]["flags"] == "m4-bootstrap-pg16"
    assert steps[upload]["with"]["disable_search"] is True  # this report and no other
    assert steps[upload]["with"]["fail_ci_if_error"] is False


def test_the_raster_service_tests_upload_their_coverage():
    """The service's own tests run in this job only; unreported, the lines they reach read as unhit."""
    job = JOBS["raster-service-tests"]
    steps = job["steps"]
    runs = [s.get("run") or "" for s in steps]
    tests = next(i for i, r in enumerate(runs) if "test_*.py" in r.split())
    export = next(i for i, r in enumerate(runs) if "-o coverage-raster-service.xml" in r)
    guard = next(i for i, r in enumerate(runs) if "--report coverage-raster-service.xml" in r)
    (upload,) = [i for i, s in enumerate(steps) if s.get("uses") == ACTION]
    assert tests < export < guard < upload
    data = steps[tests]["env"]["COVERAGE_FILE"]
    assert data == "${{ github.workspace }}/.coverage.raster-service"
    words = shlex.split(runs[tests])
    assert "--cov=$GITHUB_WORKSPACE/services/raster-service" in words
    assert "--cov-config=$GITHUB_WORKSPACE/config/coverage-live-integration.rc" in words
    assert "--cov-report=" in words
    assert "--data-file=.coverage.raster-service" in runs[export].split()
    # Product lines only: a test file counted with them is always covered.
    assert "--omit=*/tests/*,*/test_*.py" in runs[export].split()
    assert "--require-file services/raster-service/object_store.py" in runs[guard]
    assert any("pytest-cov" in r for r in runs[:tests])


def _require_coverage_guard_execution(run, where):
    """The guard must run, not merely have its name in an echo or --help command."""
    words = shlex.split(run)
    assert words[:2] == ["python", "scripts/ci/codecov_coverage_guard.py"], where
    options = words[2:]
    assert len(options) % 2 == 0, where
    allowed = {"--report", "--prefix", "--require-file", "--forbid-prefix"}
    assert all(
        name in allowed and not value.startswith("-")
        for name, value in zip(options[::2], options[1::2], strict=True)
    ), where
    assert options[::2].count("--report") == 1 and "--prefix" in options[::2], where


@pytest.mark.parametrize("prefix,extra", [("echo ", ""), ("", "--help "), ("", "-h ")])
def test_guard_execution_refuses_echo_and_help(prefix, extra):
    run = "python scripts/ci/codecov_coverage_guard.py --report coverage.xml --prefix services"
    _require_coverage_guard_execution(run, "valid guard")
    with pytest.raises(AssertionError):
        _require_coverage_guard_execution(
            prefix + run.replace("--report", extra + "--report"), "mutated guard"
        )


def test_no_report_check_is_skipped_or_silenced():
    """A check that does not run, or whose failure is hidden, lets a report without lines through.

    It reads `if`, `continue-on-error` and shell operators; not every way a shell can hide one."""
    found = set()
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            for step in job.get("steps", []):
                run = step.get("run") or ""
                if "codecov_coverage_guard.py" in run or "coverage xml" in run:
                    found.add((path.name, name, "guard.py" in run))
                    where = (path.name, name, step.get("name") or run)
                    assert not {"continue-on-error", "if"} & (set(step) | set(job)), where
                    assert not set("|&;") & set(run), where  # as in `|| true`
                    if "codecov_coverage_guard.py" in run:
                        _require_coverage_guard_execution(run, where)
    jobs = [("ci.yml", name) for name in (*_REPORTING_JOBS, LATE)]
    jobs += [
        ("m4-bootstrap-pg16.yml", "restricted-pg16"),
        ("notification-rollout.yml", "notification-rollout"),
    ]
    assert found == {(*job, guard) for job in jobs for guard in (False, True)}


def test_unit_reexport_is_validated_from_repo_root():
    commands = [step.get("run", "") for step in JOBS["unit-tests-report"]["steps"]]
    assert any("--data-file=.coverage" in command for command in commands)
    assert any("--include=services/*" in command for command in commands)
    assert any("--report coverage-unit.xml" in command for command in commands)


# The live certification steps that drive the real auth app and the real platform app,
# and the coverage source each must collect into the shared live data file.
LIVE_AUTH_COVERAGE = {
    "tests_v9/test_mfa_hardening_integration_v29_5.py": ("--cov=services/auth",),
    "tests_v9/test_auth_admin_tenant_scope_live_pg.py": ("--cov=services/auth",),
    "tests_v9/test_auth_admin_authz_live_pg_redis.py": ("--cov=services/auth",),
    "tests_v9/test_platform_denial_log_scope_live.py": (
        "--cov=services/sahool-platform/api",
        "--cov=services/sahool-platform/core",
    ),
}


@pytest.mark.parametrize("test_file,sources", sorted(LIVE_AUTH_COVERAGE.items()))
def test_live_auth_steps_append_to_one_coverage_file(test_file, sources):
    steps = JOBS["integration-tests"]["steps"]
    selected = [s for s in steps if test_file in (s.get("run") or "")]
    assert len(selected) == 1, test_file
    step = selected[0]
    assert step["env"]["COVERAGE_FILE"] == ".coverage.integration-auth"
    words = step["run"].split()
    assert words[:5] == ["pytest", "-v", "-m", "integration", "-rs"], step["run"]
    assert "--cov-append" in words and "--cov-report=" in words
    assert not any(w.startswith("--cov-fail-under") for w in words), "no floor on live lanes"
    assert set(sources) <= set(words), step["run"]


def _live_auth_reporting_positions(steps):
    """Preserve coverage ordering and allow only the exact raster evidence tail."""
    runs = [s.get("run") or "" for s in steps]
    export = next(i for i, r in enumerate(runs) if "-o coverage-integration-auth.xml" in r)
    guard = next(i for i, r in enumerate(runs) if "--report coverage-integration-auth.xml" in r)
    upload = next(i for i, s in enumerate(steps) if s.get("uses") == ACTION)
    live = [i for i, r in enumerate(runs) if _pytest_calls(r)]
    assert max(live) < export < guard < upload, "live < export < guard < Codecov is required"
    assert steps[upload + 1 :] == [RASTER_EVIDENCE_UPLOAD], (
        "only the exact raster evidence upload may follow Codecov"
    )
    return runs, export, guard


def test_live_auth_export_is_guarded_after_every_live_step():
    runs, export, guard = _live_auth_reporting_positions(JOBS["integration-tests"]["steps"])
    assert "--data-file=.coverage.integration-auth" in runs[export], runs[export]
    assert "--include=services/*" in runs[export], "the export must keep every live service"
    assert "--omit=services/auth/tests/*,*/tests/*,*/test_*.py" in runs[export], runs[export]
    words = runs[guard].split()
    prefixes = [words[i + 1] for i, w in enumerate(words) if w == "--prefix"]
    assert prefixes == ["services"], f"live report prefixes: {prefixes}"
    assert "--forbid-prefix services/auth/tests" in runs[guard], runs[guard]
    for required in (
        "services/auth/routers/users.py",
        "services/auth/routers/invitations.py",
        "services/auth/session_tokens.py",
        "services/sahool-platform/api/routers/security_audit.py",
        # Reached only by live certification steps (#1508 read anomaly_store_pg.py at 35%).
        "services/vegetation-analysis-service/anomaly_store_pg.py",
        "services/soil-service/plan_copy_store.py",
        # Reached first by the fixture-backed soil HTTP step (lab c10-1961-v1, mutant B7).
        "services/soil-service/routers/p5_certification.py",
    ):
        assert f"--require-file {required}" in runs[guard], required


def test_the_second_half_exports_and_guards_its_own_coverage():
    steps = JOBS[LATE]["steps"]
    runs = [s.get("run") or "" for s in steps]
    export = next(i for i, r in enumerate(runs) if "-o coverage-integration-late.xml" in r)
    first = next(
        r
        for r in (s.get("run") or "" for s in JOBS["integration-tests"]["steps"])
        if "-o coverage-integration-auth.xml" in r
    )
    assert runs[export] == first.replace("integration-auth.xml", "integration-late.xml")
    assert max(i for i, r in enumerate(runs) if _pytest_calls(r)) < export
    assert [s.get("uses") for s in steps[export:]] == [None, None, ACTION]
    guard = runs[export + 1].split()
    assert guard[:4] == [
        "python",
        "scripts/ci/codecov_coverage_guard.py",
        "--report",
        "coverage-integration-late.xml",
    ]
    assert "--forbid-prefix services/auth/tests" in runs[export + 1]
    # Reached by the maintenance schedule step of this half.
    required = "services/sahool-platform/api/routers/equipment.py"
    assert f"--require-file {required}" in runs[export + 1]


def test_the_shared_run_uploads_its_coverage():
    """The harvest settlement runs live in this job alone, and Codecov read it as unhit."""
    steps = JOBS["integration-general"]["steps"]
    runs = [(s.get("run") or "").strip() for s in steps]
    shared = runs.index(SHARED_RUN)
    assert steps[shared]["env"]["COVERAGE_FILE"] == ".coverage.integration-general"
    options = steps[shared]["env"]["PYTEST_ADDOPTS"].split()
    assert {"--cov=services", f"--cov-config={LIVE_RC}", "--cov-report="} <= set(options)
    assert not any(option.startswith("--cov-fail-under") for option in options)
    first = next(
        s["run"]
        for s in JOBS["integration-tests"]["steps"]
        if "-o coverage-integration-auth.xml" in (s.get("run") or "")
    )
    assert runs[shared + 1] == first.replace("integration-auth", "integration-general").strip()
    guard = runs[shared + 2].split()
    assert guard[:4] == [
        "python",
        "scripts/ci/codecov_coverage_guard.py",
        "--report",
        "coverage-integration-general.xml",
    ]
    assert "--forbid-prefix services/auth/tests" in runs[shared + 2]
    required = "services/sahool-platform/api/harvest_models.py"
    assert f"--require-file {required}" in runs[shared + 2]
    assert [s.get("uses") for s in steps[shared:]] == [None, None, None, ACTION]


def test_soil_http_step_measures_the_p5_routes_before_the_live_export():
    """The live report requires p5_certification.py; this step is what reaches it (mutant B6)."""
    steps = JOBS["integration-tests"]["steps"]
    runs, export, _ = _live_auth_reporting_positions(steps)
    target = "services/soil-service/test_soil_spatial_validation.py"
    selected = [i for i, r in enumerate(runs) if i < export and target in r.split()]
    assert len(selected) == 1, "one fixture-backed soil HTTP step must feed the live report"
    step = steps[selected[0]]
    assert step["env"]["COVERAGE_FILE"] == ".coverage.integration-auth"
    words = step["run"].split()
    assert words[0] == "pytest"
    assert {"--cov=services", "--cov-append", "--cov-report="} <= set(words), step["run"]


def test_unit_report_requires_eo_season_and_a_test_that_reaches_it():
    """--require-file eo_season.py passes only while the unit job runs its test (mutant B5)."""
    keys = ("unit-tests-part-2", "unit-tests-report")
    runs = [step.get("run") or "" for key in keys for step in JOBS[key]["steps"]]
    guard = next(r for r in runs if "--report coverage-unit.xml" in r)
    assert "--require-file services/raster-service/eo_season.py" in guard
    groups = [
        line.split()
        for r in runs
        for line in r.splitlines()
        if line.lstrip().startswith("run_group services/raster-service/")
    ]
    assert len(groups) == 1
    assert "services/raster-service/test_eo_season.py" in groups[0]
    assert "services/raster-service/test_change_comparison_evidence.py" in groups[0]


@pytest.mark.parametrize(
    "change",
    ["missing", "duplicate", "extra-command", "extra-action", "late-pytest", "early-codecov"],
)
def test_live_auth_reporting_rejects_extra_steps_and_reordering(change):
    steps = deepcopy(JOBS["integration-tests"]["steps"])
    expected_error = "only the exact raster evidence upload"
    if change == "missing":
        steps.pop()
    elif change == "duplicate":
        steps.append(deepcopy(steps[-1]))
    elif change == "extra-command":
        steps.append({"name": "Unexpected command", "run": "echo unreviewed"})
    elif change == "extra-action":
        steps.append({"uses": RASTER_EVIDENCE_UPLOAD["uses"]})
    elif change == "late-pytest":
        steps.insert(
            -1, {"name": "Late test", "run": "pytest tests_v9/test_codecov_coverage_wiring.py"}
        )
        expected_error = "live < export < guard < Codecov"
    else:
        upload = next(i for i, step in enumerate(steps) if step.get("uses") == ACTION)
        steps.insert(upload - 1, steps.pop(upload))
        expected_error = "live < export < guard < Codecov"
    with pytest.raises(AssertionError, match=expected_error):
        _live_auth_reporting_positions(steps)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"name": "Other upload"}, id="different-name"),
        pytest.param({"if": "success()"}, id="conditional-upload"),
        pytest.param({"uses": "actions/upload-artifact@v7"}, id="unpinned-action"),
        pytest.param({"uses": "actions/upload-artifact@" + "0" * 40}, id="different-action-pin"),
        pytest.param({"run": "echo hidden-command"}, id="injected-command"),
        pytest.param({"env": {"UPLOAD_MODE": "changed"}}, id="extra-env"),
        pytest.param({"shell": "bash"}, id="extra-shell"),
        pytest.param({"working-directory": "."}, id="different-working-directory"),
        pytest.param({"continue-on-error": True}, id="ignore-upload-failure"),
    ],
)
def test_live_auth_reporting_rejects_changed_raster_upload_headers(overrides):
    steps = deepcopy(JOBS["integration-tests"]["steps"])
    steps[-1].update(overrides)
    with pytest.raises(AssertionError, match="only the exact raster evidence upload"):
        _live_auth_reporting_positions(steps)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("name", "other-evidence"),
        ("path", "${{ runner.temp }}/"),
        ("if-no-files-found", "warn"),
        ("retention-days", 90),
        ("overwrite", True),
    ],
)
def test_live_auth_reporting_rejects_changed_raster_upload_inputs(key, value):
    steps = deepcopy(JOBS["integration-tests"]["steps"])
    steps[-1]["with"][key] = value
    with pytest.raises(AssertionError, match="only the exact raster evidence upload"):
        _live_auth_reporting_positions(steps)


# CI-LIVE-PG-COVERAGE-UNREPORTED-01: every certification step appends its coverage to the
# job's one data file. The shared run (job integration-general) keeps its command: the lab
# runner (scripts/lab/run_certification.py) matches it verbatim.
SHARED_RUN = "pytest -v -m integration --tb=short"
LIVE_DATA_FILE = ".coverage.integration-auth"
LIVE_RC = "config/coverage-live-integration.rc"
NOTIFICATION_WORKFLOW = ROOT / ".github/workflows/notification-rollout.yml"
NOTIFICATION_DATA = ".coverage.notification-nats"
NOTIFICATION_REPORT = "coverage-notification-nats.xml"
CANONICAL_WORKER = "services/sahool-platform/workers/canonical_execution_learning_worker.py"
NOTIFICATION_GROUPS = (
    (
        "NOTIFICATION_ROLLOUT_CERTIFICATION_REQUIRED",
        {
            "tests_v9/test_notification_queue_rollout.py",
            "tests_v9/test_notification_delivery_reliability.py",
            "tests_v9/test_notification_subjects_prefix.py",
            "tests/architecture/test_notification_rollout_postgres_image.py",
        },
    ),
    (
        "NATS_LEAST_PRIVILEGE_LIVE_REQUIRED",
        {
            "tests_v9/test_nats_least_privilege.py",
            "tests_v9/test_nats_password_expansion.py",
        },
    ),
)


def _notification_document():
    return yaml.safe_load(NOTIFICATION_WORKFLOW.read_text(encoding="utf-8"))


def _blocking_words(step):
    assert "if" not in step and step.get("continue-on-error", False) is False, (
        "notification reporting steps must block on failure and have no condition"
    )
    assert step.get("working-directory", ".") in {".", "${{ github.workspace }}"}, (
        "notification pytest/export/guard commands must use the Git root"
    )
    assert "PYTEST_ADDOPTS" not in (step.get("env") or {}), (
        "notification tests must not inherit hidden pytest selection overrides"
    )
    text = re.sub(r"\\\n\s*", " ", (step.get("run") or "").strip())
    assert "\n" not in text, "notification reporting step must execute one command"
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    words = list(lexer)
    assert words and not any(set(word) <= set(";&|<>") for word in words), (
        "notification reporting command must not hide or swallow execution"
    )
    return words


def _option_values(words, option):
    return [words[i + 1] for i, word in enumerate(words[:-1]) if word == option]


def _notification_reporting_contract(document):
    # PyYAML's YAML 1.1 loader represents the Actions `on` key as True.
    assert document.get("on", document.get(True)) == CI_WORKFLOW.get("on", CI_WORKFLOW.get(True)), (
        "notification sixth report must run for the same events as the existing five"
    )
    job = document["jobs"]["notification-rollout"]
    assert "if" not in job and job.get("continue-on-error", False) is False, (
        "notification report job must not be conditional or ignore failures"
    )
    for container in (document, job):
        assert "PYTEST_ADDOPTS" not in (container.get("env") or {}), (
            "notification tests must not inherit hidden pytest selection overrides"
        )
        defaults = (container.get("defaults") or {}).get("run") or {}
        assert defaults.get("working-directory", ".") in {".", "${{ github.workspace }}"}, (
            "notification inherited working directory must remain the Git root"
        )
    steps = job["steps"]
    proofs = []
    expected_coverage = {
        "--cov=services",
        f"--cov-config={LIVE_RC}",
        "--cov-append",
        "--cov-report=",
    }
    for required, paths in NOTIFICATION_GROUPS:
        selected = [(i, s) for i, s in enumerate(steps) if required in (s.get("env") or {})]
        assert len(selected) == 1, "notification live test group is missing or duplicated"
        index, step = selected[0]
        words = _blocking_words(step)
        assert words[0] == "pytest" and paths <= set(words), (
            "notification tests must execute their existing real-service selection"
        )
        assert step["env"][required] == "1", "notification live tests must not silently skip"
        assert step["env"].get("COVERAGE_FILE") == NOTIFICATION_DATA, (
            "notification pytest data must use the shared report file"
        )
        assert {word for word in words if word.startswith("--cov")} == expected_coverage, (
            "notification pytest coverage must append services with the live config"
        )
        expected_words = {"pytest", "-v", "-rs"} | paths | expected_coverage
        assert len(words) == len(expected_words) and set(words) == expected_words, (
            "notification pytest must execute the complete selection without collect-only or filters"
        )
        proofs.append(index)
    exports = [
        (i, s) for i, s in enumerate(steps) if f"-o {NOTIFICATION_REPORT}" in (s.get("run") or "")
    ]
    guards = [
        (i, s) for i, s in enumerate(steps) if "codecov_coverage_guard.py" in (s.get("run") or "")
    ]
    uploads = [
        (i, s)
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("codecov/codecov-action@")
    ]
    assert len(exports) == len(guards) == len(uploads) == 1, (
        "notification coverage requires one export, blocking guard and explicit upload"
    )
    export, export_step = exports[0]
    guard, guard_step = guards[0]
    upload, upload_step = uploads[0]
    assert max(proofs) < export < guard < upload, (
        "notification reporting order must be tests/export/guard/upload"
    )
    words = _blocking_words(export_step)
    assert words[:4] == ["python", "-m", "coverage", "xml"], (
        "notification export must execute coverage"
    )
    expected_export = [
        f"--data-file={NOTIFICATION_DATA}",
        f"--rcfile={LIVE_RC}",
        "--include=services/*",
        "--omit=*/tests/*,*/test_*.py",
        "-o",
        NOTIFICATION_REPORT,
    ]
    assert sorted(words[4:]) == sorted(expected_export), (
        "notification export must preserve services paths without duplicate filtering overrides"
    )
    assert _option_values(words, "-o") == [NOTIFICATION_REPORT], (
        "notification export output mismatch"
    )
    words = _blocking_words(guard_step)
    assert words[:2] == ["python", "scripts/ci/codecov_coverage_guard.py"], (
        "notification path guard must execute"
    )
    expected_guard = [
        "--report",
        NOTIFICATION_REPORT,
        "--prefix",
        "services",
        "--require-file",
        CANONICAL_WORKER,
    ]
    assert sorted(words[2:]) == sorted(expected_guard), (
        "notification guard must reject bypass or report override arguments"
    )
    assert _option_values(words, "--report") == [NOTIFICATION_REPORT], (
        "notification guard report mismatch"
    )
    assert _option_values(words, "--prefix") == ["services"], (
        "notification guard scope must stay services"
    )
    assert _option_values(words, "--require-file") == [CANONICAL_WORKER], (
        "notification report must include measured canonical worker hits"
    )
    assert "if" not in upload_step and upload_step.get("continue-on-error", False) is False, (
        "notification upload must not be conditionally omitted"
    )
    assert upload_step["uses"] == ACTION, "notification upload action must keep the existing pin"
    assert upload_step["with"] == {
        "files": NOTIFICATION_REPORT,
        "flags": "notification-nats",
        "disable_search": True,
        "fail_ci_if_error": False,
    }, "notification upload must use its distinct explicit report and existing transport policy"
    assert any("pytest-cov" in (s.get("run") or "") for s in steps[: min(proofs)]), (
        "notification coverage plugin must be installed before pytest"
    )
    return proofs, export, guard, upload


def test_notification_live_steps_publish_services_coverage():
    _notification_reporting_contract(_notification_document())


@pytest.mark.parametrize("group", [0, 1], ids=["notification-pg", "least-privilege-nats"])
@pytest.mark.parametrize(
    "weakening",
    [
        "missing-step",
        "conditional",
        "continue-on-error",
        "echo",
        "swallow",
        "missing-coverage",
        "wrong-data",
        "wrong-config",
        "missing-append",
        "wrong-source",
        "disabled-live",
        "collect-only",
        "selection-filter",
        "hidden-selection",
        "wrong-cwd",
    ],
)
def test_notification_rejects_an_incomplete_live_test_group(group, weakening):
    document = _notification_document()
    proofs, _, _, _ = _notification_reporting_contract(document)
    steps = document["jobs"]["notification-rollout"]["steps"]
    step = steps[proofs[group]]
    if weakening == "missing-step":
        steps.pop(proofs[group])
    elif weakening == "conditional":
        step["if"] = "github.event_name == 'workflow_dispatch'"
    elif weakening == "continue-on-error":
        step["continue-on-error"] = True
    elif weakening == "echo":
        step["run"] = "echo " + step["run"]
    elif weakening == "swallow":
        step["run"] += " || true"
    elif weakening == "missing-coverage":
        step["run"] = step["run"].replace("--cov=services", "")
    elif weakening == "wrong-data":
        step["env"]["COVERAGE_FILE"] = ".coverage.unrelated"
    elif weakening == "wrong-config":
        step["run"] = step["run"].replace(LIVE_RC, ".coveragerc")
    elif weakening == "missing-append":
        step["run"] = step["run"].replace("--cov-append", "")
    elif weakening == "wrong-source":
        step["run"] = step["run"].replace("--cov=services", "--cov=agents/notification")
    elif weakening == "disabled-live":
        step["env"][NOTIFICATION_GROUPS[group][0]] = "0"
    elif weakening == "collect-only":
        step["run"] += " --collect-only"
    elif weakening == "selection-filter":
        step["run"] += " -m unit"
    elif weakening == "hidden-selection":
        step["env"]["PYTEST_ADDOPTS"] = "--collect-only"
    else:
        step["working-directory"] = "services/sahool-platform"
    with pytest.raises(AssertionError, match="notification"):
        _notification_reporting_contract(document)


@pytest.mark.parametrize(
    "weakening",
    [
        "conditional-job",
        "ignored-job-failure",
        "path-filter",
        "job-selection",
        "workflow-selection",
        "job-cwd",
        "workflow-cwd",
    ],
)
def test_notification_report_cannot_be_omitted_or_reconfigured_at_job_level(weakening):
    document = _notification_document()
    _notification_reporting_contract(document)
    job = document["jobs"]["notification-rollout"]
    if weakening == "conditional-job":
        job["if"] = False
    elif weakening == "ignored-job-failure":
        job["continue-on-error"] = True
    elif weakening == "path-filter":
        document.get("on", document.get(True))["pull_request"] = {
            "paths": ["agents/notification/**"]
        }
    elif weakening == "job-selection":
        job["env"] = {"PYTEST_ADDOPTS": "--collect-only"}
    elif weakening == "workflow-selection":
        document["env"] = {"PYTEST_ADDOPTS": "--collect-only"}
    else:
        container = job if weakening == "job-cwd" else document
        container["defaults"] = {"run": {"working-directory": "services/sahool-platform"}}
    with pytest.raises(AssertionError, match="notification"):
        _notification_reporting_contract(document)


@pytest.mark.parametrize(
    "weakening",
    [
        "early-export",
        "early-upload",
        "missing-guard",
        "guard-conditional",
        "guard-ignore-failure",
        "guard-swallow",
        "guard-help",
        "guard-report-override",
        "guard-cwd",
        "missing-worker",
        "duplicate-include",
        "duplicate-omit",
        "wrong-export-data",
        "export-cwd",
        "wrong-report",
        "wrong-flag",
        "upload-conditional",
    ],
)
def test_notification_rejects_incomplete_or_misrouted_reporting(weakening):
    document = _notification_document()
    proofs, export, guard, upload = _notification_reporting_contract(document)
    steps = document["jobs"]["notification-rollout"]["steps"]
    if weakening == "early-export":
        steps.insert(min(proofs), steps.pop(export))
    elif weakening == "early-upload":
        steps.insert(guard, steps.pop(upload))
    elif weakening == "missing-guard":
        steps.pop(guard)
    elif weakening == "guard-conditional":
        steps[guard]["if"] = False
    elif weakening == "guard-ignore-failure":
        steps[guard]["continue-on-error"] = True
    elif weakening == "guard-swallow":
        steps[guard]["run"] += " || true"
    elif weakening == "guard-help":
        steps[guard]["run"] += " --help"
    elif weakening == "guard-report-override":
        steps[guard]["run"] += " --report=coverage-unit.xml"
    elif weakening == "guard-cwd":
        steps[guard]["working-directory"] = "services/sahool-platform"
    elif weakening == "missing-worker":
        steps[guard]["run"] = steps[guard]["run"].replace(f"--require-file {CANONICAL_WORKER}", "")
    elif weakening == "duplicate-include":
        steps[export]["run"] += " --include=services/sahool-platform/workers/*"
    elif weakening == "duplicate-omit":
        steps[export]["run"] += " --omit=services/soil-service/*"
    elif weakening == "wrong-export-data":
        steps[export]["run"] = steps[export]["run"].replace(
            NOTIFICATION_DATA, ".coverage.unrelated"
        )
    elif weakening == "export-cwd":
        steps[export]["working-directory"] = "services/sahool-platform"
    elif weakening == "wrong-report":
        steps[upload]["with"]["files"] = "coverage-unit.xml"
    elif weakening == "wrong-flag":
        steps[upload]["with"]["flags"] = "unit-tests"
    else:
        steps[upload]["if"] = "github.event_name == 'workflow_dispatch'"
    with pytest.raises(AssertionError, match="notification"):
        _notification_reporting_contract(document)


def _pytest_calls(run: str) -> list[str]:
    joined = re.sub(r"\\\n\s*", " ", run)
    return [m.group(0).strip() for m in re.finditer(r"(?<![\w-])pytest\b[^\n]*", joined)]


def live_steps_without_coverage(steps: list[dict]) -> list[str]:
    """Names of certification steps whose pytest calls do not append to the live data file."""
    missing = []
    for step in steps:
        calls = _pytest_calls(step.get("run") or "")
        if not calls:
            continue
        env = step.get("env") or {}
        ok = env.get("COVERAGE_FILE") == LIVE_DATA_FILE
        for call in calls:
            words = call.split()
            ok = ok and "--cov-append" in words and "--cov-report=" in words
            ok = ok and any(w.startswith("--cov=") for w in words)
            ok = ok and not any(w.startswith("--cov-fail-under") for w in words)
        if not ok:
            missing.append(step.get("name", "<unnamed>"))
    return missing


def test_every_live_certification_step_appends_to_the_job_coverage():
    steps = [*JOBS["integration-tests"]["steps"], *JOBS[LATE]["steps"]]
    missing = live_steps_without_coverage(steps)
    assert not missing, (
        f"certification steps whose live-only lines Codecov would read as uncovered: {missing}"
    )
    calls = [c for s in steps for c in _pytest_calls(s.get("run") or "")]
    assert SHARED_RUN not in calls, "the shared run has its own job"
    certified = [c for c in calls if "--cov=services " in c + " "]
    assert len(certified) >= 25, f"the service-wide live lane looks empty: {len(certified)}"
    for call in certified:
        assert f"--cov-config={LIVE_RC}" in call, (
            f"{call}: the root .coveragerc omits the soil stores and decision-service, which "
            "only these live steps reach"
        )


def test_live_coverage_config_omits_only_test_code():
    import configparser

    parser = configparser.ConfigParser()
    parser.read(ROOT / LIVE_RC, encoding="utf-8")
    omit = {line.strip() for line in parser["run"]["omit"].splitlines() if line.strip()}
    assert omit == {"*/tests/*", "*/test_*.py"}, f"live lane must omit test code only: {omit}"


def test_live_coverage_check_flags_a_step_without_coverage():
    """Negative control: the checker refuses a certification step with no --cov."""
    steps = [
        {
            "name": "covered",
            "env": {"COVERAGE_FILE": LIVE_DATA_FILE},
            "run": "pytest -v -m integration -rs tests_v9/a.py --cov=services --cov-append "
            "--cov-report=",
        },
        {"name": "bare", "env": {}, "run": "pytest -v -m integration -rs tests_v9/b.py"},
        {
            "name": "wrong-file",
            "env": {"COVERAGE_FILE": ".coverage"},
            "run": "pytest -v -m integration -rs tests_v9/c.py --cov=services --cov-append "
            "--cov-report=",
        },
        {
            "name": "two-calls",
            "env": {"COVERAGE_FILE": LIVE_DATA_FILE},
            "run": "pytest tests_v9/d.py --cov=services --cov-append --cov-report=\n"
            "pytest tests_v9/e.py",
        },
    ]
    assert live_steps_without_coverage(steps) == ["bare", "wrong-file", "two-calls"], (
        "the live-coverage checker missed a step that drops its coverage"
    )


def test_codecov_waits_for_every_report_before_notifying():
    """It waits for the reports that every PR sends. One that only some PRs send is not waited
    for: Codecov would never answer the others. It counts itself in when it arrives."""
    options = yaml.safe_load((ROOT / "codecov.yml").read_text(encoding="utf-8"))
    always, by_path = 0, {}
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        sent = sum(
            str(step.get("uses", "")).startswith("codecov/codecov-action@")
            for job in workflow.get("jobs", {}).values()
            for step in job.get("steps", [])
        )
        events = workflow.get("on", workflow.get(True))
        pull = (events.get("pull_request") or {}) if isinstance(events, dict) else {}
        if sent and "paths" in pull:
            by_path[path.name] = sent
        else:
            always += sent
    assert by_path == {"m4-bootstrap-pg16.yml": 1}
    uploads = always
    assert uploads == 9
    assert options["codecov"]["notify"]["after_n_builds"] == uploads
    assert options["comment"]["after_n_builds"] == uploads
    assert "coverage" not in options
    assert "ignore" not in options
    assert "fixes" not in options


def test_decision_service_coverage_omits_test_source_only():
    cfg = (ROOT / "services/decision-service/.coveragerc").read_text(encoding="utf-8")
    assert "*/tests/*" in cfg
    assert "*/main.py" not in cfg, "production source must stay measured; only tests are omitted"
    assert "*/persistence.py" not in cfg, (
        "production source must stay measured; only tests are omitted"
    )


def _fake_report(tmp_path, filenames):
    for filename in filenames:
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    root = ET.Element("coverage")
    ET.SubElement(ET.SubElement(root, "sources"), "source").text = str(tmp_path)
    classes = ET.SubElement(ET.SubElement(root, "packages"), "classes")
    for filename in filenames:
        node = ET.SubElement(classes, "class", {"filename": filename})
        ET.SubElement(
            ET.SubElement(node, "lines"),
            "line",
            {"number": "1", "hits": "1"},
        )
    report = tmp_path / "report.xml"
    ET.ElementTree(root).write(report)
    return report


def test_unmatched_and_duplicate_paths_fail_closed(tmp_path):
    filename = "services/sahool-platform/api/foo.py"
    report = _fake_report(tmp_path, [filename])
    prefixes = ("services/sahool-platform/api",)
    assert validate_report(report, tmp_path, prefixes, (filename,)) == (1, 1, 1)
    xml = ET.parse(report)
    xml.find(".//class").set("filename", "foo.py")
    xml.write(report)
    with pytest.raises(CoveragePathError, match="out-of-scope"):
        validate_report(report, tmp_path, prefixes, (filename,))
    xml.find(".//class").set("filename", filename)
    ET.SubElement(xml.find(".//classes"), "class", {"filename": filename})
    xml.write(report)
    with pytest.raises(CoveragePathError, match="duplicate"):
        validate_report(report, tmp_path, prefixes, (filename,))


@pytest.mark.parametrize("weakening", ["missing-worker", "zero-worker-hits"])
def test_notification_report_requires_the_worker_and_actual_hits(tmp_path, weakening):
    report = _fake_report(tmp_path, [CANONICAL_WORKER])
    assert validate_report(report, tmp_path, ("services",), (CANONICAL_WORKER,)) == (1, 1, 1)
    xml = ET.parse(report)
    if weakening == "missing-worker":
        name = "services/other_worker.py"
        (tmp_path / name).write_text("value = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", name], cwd=tmp_path, check=True)
        xml.find(".//class").set("filename", name)
    else:
        xml.find(".//line").set("hits", "0")
    xml.write(report)
    with pytest.raises(CoveragePathError, match="required source has no measured hits"):
        validate_report(report, tmp_path, ("services",), (CANONICAL_WORKER,))


def test_root_export_preserves_same_basenames_in_two_packages(tmp_path):
    paths = (
        "services/sahool-platform/api/same.py",
        "services/sahool-platform/core/same.py",
    )
    for filename in paths:
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value = 7\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    database = tmp_path / "services/sahool-platform/.coverage"
    cov = coverage.Coverage(data_file=str(database))
    cov.start()
    for filename in paths:
        runpy.run_path(str(tmp_path / filename))
    cov.stop()
    cov.save()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "coverage",
            "xml",
            "--data-file=services/sahool-platform/.coverage",
            "--include=services/sahool-platform/api/*,services/sahool-platform/core/*",
            "-o",
            "coverage-platform.xml",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert validate_report(
        tmp_path / "coverage-platform.xml",
        tmp_path,
        ("services/sahool-platform/api", "services/sahool-platform/core"),
        paths,
    ) == (2, 2, 2)


def test_forbidden_decision_test_source_is_refused(tmp_path):
    name = "services/decision-service/tests/test_bad.py"
    report = _fake_report(tmp_path, [name])
    with pytest.raises(CoveragePathError, match="forbidden test/source path"):
        validate_report(
            report,
            tmp_path,
            ("services/decision-service",),
            (),
            ("services/decision-service/tests",),
        )


def test_untracked_coverage_path_is_refused(tmp_path):
    name = "services/decision-service/main.py"
    report = _fake_report(tmp_path, [name])
    (tmp_path / name).unlink()
    with pytest.raises(CoveragePathError, match="not tracked source"):
        validate_report(report, tmp_path, ("services/decision-service",), ())
