"""A test that needs a database runs in CI, or is listed here with the reason it does not.

LIVE-TESTS-NO-CI-JOB-RAN-01: 22 files read a database URL that no step gave them, or lay outside
``testpaths`` and were named by no step. They skipped, or were never collected, in every job, and
the jobs were green. Two things hold now:

* a file that reads such a URL, or takes one from another test, and can skip is named by a
  workflow or by a shell script under ``scripts/``, or is in one of the two lists below, which may
  only shrink;
* the commands of the step that runs them state exactly as many passes as they collect, so a skip,
  a lost file or a new test without its number is red.

Not seen: a tests_v9 file that reads ``TEST_DATABASE_URL`` alone and skips for another reason, such
as the role of that URL. The shared step collects it, and only that step's log shows the skip.
"""

from __future__ import annotations

import ast
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

from tests_v9.test_outbox_integrity_shards import _after, _pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
STEP = next(
    step
    for step in JOBS["integration-certifications-late"]["steps"]
    if str(step.get("name", "")).startswith("Live proofs that no other step runs")
)
REDIS_STEP = next(
    step
    for step in JOBS["unit-tests-part-2"]["steps"]
    if "test_auth_enrollment_redis_acl.py" in str(step.get("run", ""))
)

READS_A_DATABASE = re.compile(
    r"""(?:getenv\(|environ(?:\.get\(|\[))\s*["'](\w*(?:DATABASE|ADMIN|POSTGIS|POSTGRES|PG)\w*URL|\w*DSN)["']"""
)
# A test file as a command writes it: neither the end of a longer name nor the start of one (.bak).
NAMES_A_TEST = re.compile(r"(?<![\w./-])(?:\.{1,2}/)*((?:[\w.-]+/)*test_\w+\.py)(?![\w/-]|\.\w)")
DATABASE_NAME = re.compile(r"(?:\w*URL|\w*DSN)")
# What a command of the step may say to pytest beside its files: one more word could narrow the
# run, or take the count of passes away.
COMMAND = re.compile(
    r"pytest -v(?: -m integration)? -rs(?: [\w./-]+/test_\w+\.py)+"
    r" -p tests_v9\.required_passes --required-passes [1-9]\d*"
    r" --cov=services --cov-config=[\w./-]+ --cov-append --cov-report="
)
# The shared step of integration-general collects tests_v9 with TEST_DATABASE_URL alone. These
# read another URL as well and fall back to that one, or need the other one for nothing they
# skip: each was seen passing, with no skip, in the logs of that job on 2026-12-28.
RUN_BY_THE_SHARED_STEP = {
    "tests_v9/test_decision_sor_staging_recipe_live_pg.py",
    "tests_v9/test_farm_book_settlement_guards_live_pg.py",
    "tests_v9/test_farm_ledger_cost_coverage_live_pg.py",
    "tests_v9/test_field_delete_ledger_409_http_live_pg.py",
    "tests_v9/test_field_delete_ledger_season_history_live_pg.py",
    "tests_v9/test_field_intelligence_endpoints.py",
    "tests_v9/test_field_state_version_bump_live_pg.py",
    "tests_v9/test_hourly_mpc_schedule_writer_live_pg.py",
    "tests_v9/test_r27_owner_write_functions_live_pg.py",
    "tests_v9/test_reconciliation_resumption_live_pg.py",
    "tests_v9/test_v310_staging_ownership_sync_live_pg.py",
    "tests_v9/test_field_list_paging_search_totals.py",
    "tests_v9/test_ledger_scope_conflict_409_http_live_pg.py",
    "tests_v9/test_ledger_scope_tuple_consistency.py",
    "tests_v9/test_pool_single_owner_audit.py",
    "tests_v9/test_rls_isolation_negative.py",
    "tests_v9/test_role_bootstrap_executable.py",
    "tests_v9/test_season_learning_refresh_workers_live_pg.py",
    "tests_v9/test_task_list_paging_filters.py",
    "tests_v9/test_v240_first_pass_convergence_live_pg.py",
    "tests_v9/test_v294_season_ledger_guard_and_denial_index_live_pg.py",
    "tests_v9/test_vra_owner_lab_pack_g9_live_pg.py",
    "tests_v9/test_w1_03_readiness_legacy_ece_live_pg.py",
    "tests_v9/test_w1_03_soil_ece_rule_live_pg.py",
    "tests_v9/test_w1_03_soil_lab_canonical_live_pg.py",
    "tests_v9/test_worker_claim_lease_live.py",
}
RUN_ANOTHER_WAY = {
    # Its workflow runs the same spatial comparison as a program: `tools.eo_acceptance.run spatial`.
    "tools/eo_acceptance/tests/test_experiments.py",
    # A unit test that starts pytest on files it writes; the URL and the skip are in their text.
    "tests_v9/test_outbox_integrity_shards.py",
}


def _tracked(*patterns: str) -> list[str]:
    done = subprocess.run(
        ["git", "ls-files", "-z", *patterns],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return [name for name in done.stdout.split("\0") if name]


def _takes_a_database(text: str) -> bool:
    """Does it take a database URL from another test, by its name or through that module?"""
    names, modules = set(), set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ImportFrom):
            if (node.module or "").rsplit(".", 1)[-1].startswith("test_"):
                names |= {a.name for a in node.names}
            modules |= {a.asname or a.name for a in node.names if a.name.startswith("test_")}
        elif isinstance(node, ast.Import):
            tests = [a for a in node.names if a.name.rsplit(".", 1)[-1].startswith("test_")]
            modules |= {(a.asname or a.name).split(".")[0] for a in tests}
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Attribute) and ast.unparse(node).split(".")[0] in modules:
            names.add(node.attr)
    return any(DATABASE_NAME.fullmatch(name) for name in names)


def _named(paths: set[str], runners: str) -> set[str]:
    """The files ``runners`` names: by the whole path, or by an ending only one file has.

    Two services may both have a tests/test_live.py; a bare name then says nothing about either.
    """
    named = set()
    for word in set(NAMES_A_TEST.findall(runners)):
        ends = {path for path in paths if path.endswith(f"/{word}")}
        if word in paths:
            named.add(word)
        elif len(ends) == 1:
            named |= ends
    return named


def _unnamed(sources: dict[str, str], runners: str) -> set[str]:
    """The files that can skip for want of a database and that nothing in ``runners`` names."""
    found = set()
    named = _named(set(sources), runners)
    for path, text in sources.items():
        urls = set(READS_A_DATABASE.findall(text))
        if path.startswith("tests_v9/"):
            urls.discard("TEST_DATABASE_URL")
        if "skip" not in text or path in named:
            continue
        if urls or _takes_a_database(text):
            found.add(path)
    return found


def _without_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_every_test_that_needs_a_database_is_run_somewhere():
    sources = {p: (ROOT / p).read_text(encoding="utf-8") for p in _tracked("*test_*.py")}
    runners = _tracked(".github/workflows/*.yml", "scripts/*.sh")
    text = "\n".join(_without_comments((ROOT / p).read_text(encoding="utf-8")) for p in runners)
    unnamed = _unnamed(sources, text)
    listed = RUN_BY_THE_SHARED_STEP | RUN_ANOTHER_WAY
    assert unnamed - listed == set(), (
        "no CI step names these by a path this reading follows (no $ROOT/, no absolute path): "
        "they skip in every job"
    )
    assert listed - unnamed == set(), "named by a step now, or gone: take them off the list"


def test_the_reading_finds_what_it_is_for():
    reads = 'DSN = os.getenv("{}")\npytest.skip("no database")\n'
    admin, general = reads.format("TEST_DATABASE_ADMIN_URL"), reads.format("TEST_DATABASE_URL")
    assert _unnamed({"tests_v9/test_a.py": admin}, "") == {"tests_v9/test_a.py"}
    assert _unnamed({"tests_v9/test_a.py": general}, "") == set()
    assert _unnamed({"services/x/test_a.py": general}, "") == {"services/x/test_a.py"}
    assert _unnamed({"services/x/test_a.py": general}, "pytest services/x/test_a.py -v") == set()
    for taken in (
        "from tests.test_b import ADMIN_URL, grant",
        "from .test_b import (\n    grant,  # (a role)\n    ADMIN_URL as A,\n)",
        "def f():\n    from tests.test_b import ADMIN_DSN",
        "from tests import test_b as m\nm.ADMIN_URL",
        "import tests.test_b\ntests.test_b.ADMIN_URL",
    ):
        other = f"{taken}\npytest.skip('no')\n"
        assert _unnamed({"services/x/test_a.py": other}, "") == {"services/x/test_a.py"}
    for harmless in ("from tests.test_b import grant", "from shared.broker import NATS_URL"):
        text = f"{harmless}\npytest.skip('no')\n"
        assert _unnamed({"services/x/test_a.py": text}, "") == set()
    # The name of a longer file is not this one's name, nor is one in a comment.
    assert _unnamed({"services/x/test_a.py": general}, "pytest services/x/my_test_a.py") != set()
    assert _without_comments("  # pytest test_a.py\nrun: true") == "run: true"
    for spelling in ("os.environ.get('{}')", 'os.environ["{}"]', 'getenv(\n    "{}", ""'):
        for name in ("W6_TEST_DATABASE_URL", "PG_DSN", "TEST_ADMIN_URL", "MCP_TEST_MARKET_DSN"):
            assert READS_A_DATABASE.findall(spelling.format(name)) == [name]


@pytest.mark.parametrize(
    ("command", "left"),
    [
        ("pytest {a}", "b"),
        ("pytest {b}", "a"),
        ("pytest ./{a}", "b"),
        ("cd services/z && pytest ../x/tests/test_live.py", "b"),
        ("pytest {a}::test_one", "b"),
        ("pytest {a} {b}", ""),
        ("pytest '{a}' \"{b}\"", ""),
        ("cd services/x && pytest tests/test_live.py", "ab"),
        ("pytest x/tests/test_live.py", "b"),
        ("pytest test_live.py", "ab"),
        ("cp {a}.bak {b}.orig", "ab"),
        ("pytest services/z/tests/test_live.py", "ab"),
        ("pytest services/x/tests/my_test_live.py", "ab"),
        ("", "ab"),
    ],
)
def test_a_name_two_files_share_hides_neither(command, left):
    files = {"a": "services/x/tests/test_live.py", "b": "services/y/tests/test_live.py"}
    text = 'DSN = os.getenv("{}")\npytest.skip("no database")\n'.format("TEST_DATABASE_ADMIN_URL")
    found = _unnamed(dict.fromkeys(files.values(), text), command.format(**files))
    assert found == {files[one] for one in left}


def _lines(run: str) -> list[list[str]]:
    return [shlex.split(line) for line in run.replace("\\\n", " ").splitlines()]


def _calls(run: str) -> list[list[str]]:
    return [line for line in _lines(run) if "pytest" in line]


def _collected(call: list[str]) -> int:
    """Collect with the command's own files and mark, in the environment the step gives it."""
    at = call.index("pytest")
    extra = dict(word.split("=", 1) for word in call[:at])
    files = [word for word in call[at:] if word.endswith(".py")]
    mark = ["-m", _after(call, "-m")] if "-m" in call else []
    path = ":".join(str(ROOT / part) for part in extra.get("PYTHONPATH", ".").split(":"))
    done = _pytest("--collect-only", "-q", "-o", "addopts=", *mark, *files, PYTHONPATH=path)
    ids = [line for line in done.stdout.splitlines() if "::" in line]
    assert done.returncode == 0 and ids, done.stdout + done.stderr
    assert {line.split("::")[0] for line in ids} == set(files), "a file gives no test to this mark"
    return len(ids)


def test_every_command_requires_as_many_passes_as_it_collects():
    calls = _calls(STEP["run"])
    assert len(calls) == 5
    for call in calls:
        assert COMMAND.fullmatch(" ".join(call[call.index("pytest") :])), call
        assert int(_after(call, "--required-passes")) == _collected(call), call


def _only_plain_commands(run: str) -> bool:
    """One psql line beside the pytest commands, and nothing joined to any: another line or command
    (exit 0, set +e, if false), a here-document or a comment could end the step early or hide a red
    command."""
    others = [line for line in _lines(run) if "pytest" not in line]
    return (
        [line[0] for line in others] == ["psql"]
        and "ON_ERROR_STOP=1" in others[0]
        and not re.search(r"[;&|`()<>#]", run)
    )


# Each is refused by one character of the check alone; brackets come in pairs, so either will do.
SOFTENED = [
    "; exit 0",
    " || true",
    " &",
    " <<E",
    " >log",
    " `true`",
    " $(true)",
    " # \\\nexit 0",
    "\nset +e",
]
PSQL_END = 'template0"\n'


@pytest.mark.parametrize(
    "before,after",
    [(PSQL_END, PSQL_END[:-1] + joined + "\n") for joined in SOFTENED]
    + [
        ("pytest", "A=1 || B=1 pytest"),
        ("ON_ERROR_STOP=1", "ON_ERROR_STOP=0"),
    ],
)
def test_a_softened_step_is_seen(before, after):
    assert before in STEP["run"]
    assert not _only_plain_commands(STEP["run"].replace(before, after, 1))


def test_the_steps_cannot_be_skipped_or_softened():
    assert set(STEP) == {"name", "env", "run"} == set(REDIS_STEP)
    assert STEP["env"]["CI_INTEGRATION_REQUIRED"] == "1"
    assert _only_plain_commands(STEP["run"])
    # The switch makes a missing redis-server a failure; pytest fails when it collects nothing.
    assert REDIS_STEP["env"] == {"REDIS_ACL_LIVE_REQUIRED": "1"}
    file = "tests_v9/test_auth_enrollment_redis_acl.py"
    assert shlex.split(REDIS_STEP["run"]) == ["pytest", "-v", "-m", "integration", file]
    for name, url in STEP["env"].items():
        if name.endswith("_URL") and name != "TEST_DATABASE_ADMIN_URL":
            assert url.startswith("postgresql://sahool_app_test:"), f"{name} is not restricted"


# No workflow sets the switch of these, so CI runs none of them: tools of an isolated lab, or a
# server CI does not raise. The farm settings page needs Node, Chromium and PostgreSQL together, and
# the certification jobs take no action such as setup-node: it waits for a job of its own. This set
# may only shrink.
SWITCHED_ON_BY_HAND = {
    (
        "services/decision-service/tests/test_farm180_browser_readback.py",
        "RUN_ISOLATED_DECISION_BROWSER",
    ),
    ("services/decision-service/tests/test_wx10_10_dispatch_authorization.py", "TEST_NATS_URL"),
    (
        "services/realtime-agent/tests/test_xiaozhi_management_ingress.py",
        "RUN_ISOLATED_LEASE_INGRESS",
    ),
    ("services/sahool-platform/tests/test_service_health_gateways.py", "SAHOOL_TEST_NGINX_DOCKER"),
    ("tests/integration/test_owner_acl_pg.py", "SAHOOL_LOCAL_CUTOVER_TESTS"),
    ("tests/test_real_data.py", "REAL_DATA_TESTS"),
    ("tests/test_real_data.py", "SENTINELHUB_CLIENT_ID"),
    ("services/sahool-platform/tests/test_water_pumping_proposal.py", "WATER_PREVIEW_TEST_PORT"),
    ("tests_v9/test_auth_refresh_atomic_redis.py", "REDIS_SERVER_BIN"),
    ("tests_v9/test_auth_refresh_atomic_redis.py", "TEST_REDIS_SERVER_BIN"),
    ("tests_v9/test_bootstrap_final_server.py", "P1_DISPOSABLE_CLUSTER_URL"),
    ("tests_v9/test_farm_settings_browser_live_pg.py", "RUN_FARM_SETTINGS_BROWSER"),
    ("tests_v9/test_frontend_lint_debt_guard.py", "SAHOOL_TEST_FRONTEND_TOOLCHAIN"),
    ("tests_v9/test_spatial_e2e_smoke.py", "SAHOOL_E2E_BASE_URL"),
    ("tests_v9/test_valve_alert_rules_promtool.py", "PROMTOOL"),
    ("tests_v9/test_vis_models.py", "VIS_GPU_MODEL"),
    ("tests_v9/test_actuator_history_acl_pg.py", "SAHOOL_DISPOSABLE_FIELD_LAB"),
    ("tests_v9/test_strict_service_commands_pg.py", "SAHOOL_LOCAL_CUTOVER_TESTS"),
}
_READS_A_NAME = re.compile(
    r"(?:getenv\(|environ\.get\(|environ\[)'(\w+)'|'(\w+)' (?:not )?in os\.environ"
)


def _read(node):
    return {a or b for a, b in _READS_A_NAME.findall(ast.unparse(node))}


def _either(node):
    """``getenv("A") or getenv("B")`` and ``getenv("A", getenv("B"))``: one of the two is enough."""
    if isinstance(node, ast.BoolOp):
        return isinstance(node.op, ast.Or)
    return isinstance(node, ast.Call) and ast.unparse(node.func).endswith(("getenv", "environ.get"))


def _switches(source, set_somewhere=frozenset()):
    """The environment names a ``skipif``, or an ``if`` that skips, looks at: there, or by a name.

    ``DSN = getenv("A") or getenv("B")`` waits for nobody when one of the two is set somewhere.
    """
    tree = ast.parse(source)
    held = {}

    def looked_at(node):
        names = _read(node)
        for part in ast.walk(node):
            if isinstance(part, ast.Name):
                names |= held.get(part.id, set())
        return names

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            read = _read(node.value)
            if isinstance(node.value, ast.Compare | ast.BoolOp):  # ON = GATE == "1"
                read = looked_at(node.value)
            if not read or (_either(node.value) and read & set_somewhere):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    held.setdefault(target.id, set()).update(read)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("skipif"):
            names |= looked_at(node)
        elif isinstance(node, ast.If) and "skip(" in ast.unparse(node):
            names |= looked_at(node.test)
    return names


def test_a_test_that_waits_for_a_switch_has_somebody_who_sets_it():
    runners = _tracked(".github/*.yml", "scripts/*.sh", "scripts/*.py")
    text = "\n".join(_without_comments((ROOT / p).read_text(encoding="utf-8")) for p in runners)
    known = set(re.findall(r"\w+", text))
    waiting = {
        (path, switch)
        for path in _tracked("*test_*.py")
        for switch in _switches((ROOT / path).read_text(encoding="utf-8"), known)
        if switch not in known
    }
    assert waiting == SWITCHED_ON_BY_HAND


def test_the_switch_of_a_test_is_read_in_both_shapes():
    assert _switches("@pytest.mark.skipif(os.getenv('A') != '1', reason='')\ndef t(): pass") == {
        "A"
    }
    assert _switches("def t():\n    if not os.environ.get('B'):\n        pytest.skip('')") == {"B"}
    named = "G = os.getenv('D')\n@pytest.mark.skipif(G != '1', reason='')\ndef t(): pass"
    assert _switches(named) == {"D"}
    either = named.replace("('D')", "('D') or os.getenv('F')")
    assert _switches(either) == {"D", "F"}
    assert _switches(either, {"F"}) == set()
    both = named.replace("('D')", "('D') and os.getenv('F')")
    assert _switches(both, {"F"}) >= {"D"}
    two_steps = named.replace("\n@", "\nON = G == '1'\n@").replace("G != '1'", "not ON")
    assert _switches(two_steps) == {"D"}
    assert _switches("@pytest.mark.skipif('E' not in os.environ, reason='')\ndef t(): pass") == {
        "E"
    }
    assert _switches("def t():\n    os.getenv('C')") == set()
