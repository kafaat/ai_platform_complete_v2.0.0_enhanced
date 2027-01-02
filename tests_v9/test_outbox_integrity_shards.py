"""The steps of Integration Tests that run in shards: no case may fall between the shards.

The outbox integrity step was 566 s of a 45-minute job: ci.yml runs its file under xdist without
one case, then that case alone. The field task step runs its files under xdist. These tests
collect the files with each step's own arguments, and measure ``tests_v9/required_passes.py``,
which makes a short shard red.
"""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _pytest(
    *args: str, cwd: Path = ROOT, seconds: float = 90, **extra: str
) -> subprocess.CompletedProcess[str]:
    """Run pytest; one that hangs fails here, with the stack of every one of its processes."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TEST_", "OUTBOX_", "PYTEST_"))}
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args]
    with subprocess.Popen(
        command,
        cwd=cwd,
        env={**env, "PYTHONPATH": str(ROOT), "PYTHONFAULTHANDLER": "1", **extra},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=True,  # the xdist workers too: they hold the pipes open
    ) as process:
        try:
            out, err = process.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGABRT)
            try:
                out, err = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                out, err = process.communicate()
            pytest.fail(f"PYTEST_HUNG: no result after {seconds} s: {command}\n{out}\n{err}")
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def _collect(*selection: str) -> list[str]:
    done = _pytest("--collect-only", "-q", "-o", "addopts=", "-m", "integration", *selection)
    ids = [line for line in done.stdout.splitlines() if line.startswith("tests_v9/")]
    assert done.returncode == 0 and ids, done.stdout + done.stderr
    return ids


WORKFLOW = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
JOBS = yaml.safe_load(WORKFLOW)["jobs"]
CERTIFICATION_JOBS = ("integration-tests", "integration-certifications-late")
COUNTED_STEPS = {
    " ".join(step["name"].split()[:3]): step
    for job in CERTIFICATION_JOBS
    for step in JOBS[job]["steps"]
    if "tests_v9.required_passes" in step.get("run", "")
}
STEPS = {name: step for name, step in COUNTED_STEPS.items() if " --dist " in step["run"]}
each_step = pytest.mark.parametrize("name", STEPS)


def _shards(run: str) -> list[list[str]]:
    lines = run.replace("\\\n", " ").splitlines()
    return [shlex.split(line) for line in lines if line.strip().startswith("pytest ")]


def _after(call: list[str], option: str) -> str:
    return call[call.index(option) + 1]


def test_the_sharded_steps_are_found():
    assert list(STEPS) == ["Field task inspection", "Outbox event integrity"]
    # Each single-database gate has its own collection check.
    assert COUNTED_STEPS.keys() - STEPS.keys() == {
        "Live proofs that",
        "Farm180 wheat scope,",
        "Field ownership and",
    }


def test_field_ownership_step_has_its_own_copy_and_runs_all_cases():
    step = COUNTED_STEPS["Field ownership and"]
    env = step["env"]
    assert env["FIELD_GEOMETRY_CERTIFICATION_REQUIRED"] == "1"
    assert env["FARM_LEDGER_INVENTORY_CERTIFICATION_REQUIRED"] == "1"
    assert (
        "CREATE DATABASE sahool_field_proofs OWNER sahool_test TEMPLATE sahool_test" in step["run"]
    )
    for key, user in (
        ("TEST_DATABASE_URL", "sahool_app_test"),
        ("TEST_DATABASE_ADMIN_URL", "sahool_test"),
    ):
        assert env[key].startswith(f"postgresql://{user}:")
        assert env[key].endswith("/sahool_field_proofs")
    (call,) = _shards(step["run"])
    files = [arg for arg in call if arg.endswith(".py")]
    assert files == [
        "tests_v9/test_field_owner_commands_live_pg.py",
        "tests_v9/test_harvest_finance_live_pg.py",
        "tests_v9/test_weather_station_archive_live_pg.py",
        "tests_v9/test_field_geometry_save_atomic_live_pg.py",
        "tests_v9/test_guarded_irrigation_calibration_live_pg.py",
        "tests_v9/test_field_fact_consumers_live_pg.py",
        "tests_v9/test_weather_owner_commands_live_pg.py",
        "tests_v9/test_recommendation_writer_boundary_live_pg.py",
        "tests_v9/test_selected_dispatch_handoff_live_pg.py",
        "tests_v9/test_embedded_writer_commands.py",
        "tests_v9/test_admin_reviewed_requeue_live_pg.py",
        "tests_v9/test_camera_owner_registration.py",
        "tests_v9/test_field_priority_queue_paging_live_pg.py",
        "tests_v9/test_notification_delivery_operator.py",
        "tests_v9/test_alert_investigation_live_pg.py",
        "tests_v9/test_input_review_live_pg.py",
        "tests_v9/test_alert_hazards_live_pg.py",
        "tests_v9/test_device_batch_live_pg.py",
    ]
    assert _after(call, "-m") == "integration"
    assert call.count("--required-passes") == 1
    assert int(_after(call, "--required-passes")) == len(_collect(*files)) == 174
    assert not {"--deselect", "-k", "||", ";", "|", "&"} & set(call)


def test_wheat_gate_requires_all_three_files_and_every_case():
    step = COUNTED_STEPS["Farm180 wheat scope,"]
    assert step["env"]["FARM180_WHEAT_CERTIFICATION_REQUIRED"] == "1"
    (call,) = _shards(step["run"])
    files = [arg for arg in call if arg.endswith(".py")]
    assert files == [
        "tests_v9/test_farm180_wheat_scope.py",
        "tests_v9/test_farm180_measurement_identity_live_pg.py",
        "tests_v9/test_farm180_root_storage_live_pg.py",
    ]
    assert _after(call, "-m") == "integration"
    assert call.count("--required-passes") == 1
    assert int(_after(call, "--required-passes")) == len(_collect(*files)) == 18
    assert not {"--deselect", "-k", "||", ";", "|", "&"} & set(call)


@each_step
def test_the_shards_together_are_every_file_once_and_their_floors_are_exact(name):
    collected, files = [], set()
    for call in _shards(STEPS[name]["run"]):
        apart = ["--deselect", _after(call, "--deselect")] if "--deselect" in call else []
        cases = [word for word in call if word.startswith("tests_v9/") and word not in apart]
        shard = _collect(*cases, *apart)
        assert int(_after(call, "--required-passes")) == len(shard)
        assert "tests_v9.required_passes" in call and "--cov-append" in call, call
        assert not {"||", "|", ";", "&", "-k"} & set(call), f"a red shard could go green: {call}"
        collected += shard
        files |= {case.split("::")[0] for case in cases}
    assert sorted(collected) == sorted(_collect(*sorted(files))), "a case runs twice or not at all"


def test_a_worker_never_uses_the_database_of_another(tmp_path):
    (tmp_path / "test_x.py").write_text(
        "from pathlib import Path\n"
        "from tests_v9 import test_outbox_event_integrity_live as m\n"
        "def test_a(worker_id):\n"
        "    assert m.ADMIN_DSN.endswith('/x_' + worker_id), m.ADMIN_DSN\n"
        "    assert m.APP_DSN.endswith('/y_' + worker_id), m.APP_DSN\n"
        "    first = next(m._WORKER_PORTS)\n"
        "    assert first < m._free_port() < first + 1000\n"
        "    Path(worker_id).write_text(str(first), encoding='utf-8')\n",
        encoding="utf-8",
    )
    # An address, not a name: the module connects when it is imported, and a name whose DNS server
    # does not answer keeps that import waiting long after its 5 s limit.
    done = _pytest(
        *("-c", os.devnull, "-n", "2", "--dist", "each", "test_x.py"),
        cwd=tmp_path,
        TEST_DATABASE_ADMIN_URL="postgresql://u:p@127.0.0.1:1/x",
        TEST_DATABASE_URL="postgresql://u:p@127.0.0.1:1/y",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    first, second = (
        int((tmp_path / worker).read_text(encoding="utf-8")) for worker in ("gw0", "gw1")
    )
    assert abs(first - second) >= 1000, "two workers take their broker ports from one range"


def test_a_run_that_hangs_fails_soon_and_shows_where(tmp_path):
    (tmp_path / "test_x.py").write_text(
        "import time\ndef test_a(): time.sleep(600)\n", encoding="utf-8"
    )
    with pytest.raises(pytest.fail.Exception, match=r"(?s)PYTEST_HUNG.*most recent call first"):
        _pytest("-c", os.devnull, "-n", "1", "test_x.py", cwd=tmp_path, seconds=5)


@pytest.mark.parametrize("name", COUNTED_STEPS)
def test_a_failure_of_any_command_turns_the_step_red(name, tmp_path):
    """The step's own text under GitHub's own shell, with every program replaced by a stub."""
    text = COUNTED_STEPS[name]["run"]
    assert set(COUNTED_STEPS[name]) == {"name", "env", "run"}, (
        "no `if`, `shell` or `continue-on-error`"
    )
    for job in CERTIFICATION_JOBS:
        assert not {"if", "continue-on-error"} & set(JOBS[job])
        # Either one replaces the shell below: `defaults` drops its -e, BASH_ENV runs a file first.
        assert "defaults" not in JOBS[job]
    assert "defaults" not in yaml.safe_load(WORKFLOW)
    assert "BASH_ENV" not in WORKFLOW, "at any level, or written to GITHUB_ENV by a step"
    calls = tmp_path / "calls"
    stub = f'#!/bin/bash\necho "${{0##*/}}" >> {calls}\n[ "$(wc -l < {calls})" != "$FAILS" ]\n'
    for program in ("psql", "pytest", "bash"):
        (tmp_path / program).write_text(stub, encoding="utf-8")
        (tmp_path / program).chmod(0o755)

    def step(fails: int) -> tuple[int, list[str]]:
        calls.write_text("", encoding="utf-8")
        shell = ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", text]
        path = f"{tmp_path}:/usr/bin:/bin"
        done = subprocess.run(
            shell, env={"PATH": path, "FAILS": str(fails)}, timeout=30, check=False
        )
        return done.returncode, calls.read_text(encoding="utf-8").split()

    green, ran = step(0)
    assert green == 0 and ran.count("pytest") == len(re.findall(r"(?<!\S)pytest(?= )", text))
    databases = 4 if name in STEPS else 1
    assert ran.count("psql") >= databases, "every worker's database has a command of its own"
    for number, program in enumerate(ran, 1):
        red, before = step(number)
        assert red != 0 and len(before) == number, f"{program} (call {number}) failed unnoticed"


@each_step
def test_each_worker_has_a_database_the_step_creates(name):
    run, env = STEPS[name]["run"], STEPS[name]["env"]
    call = _shards(run)[0]
    workers = re.search(r"for worker in ([^;]+);", run)[1].split()
    assert workers == [f"gw{n}" for n in range(int(_after(call, "-n")))]
    prepared = env["TEST_DATABASE_URL"].rsplit("/", 1)[1]
    assert env["TEST_DATABASE_ADMIN_URL"].endswith(f"/{prepared}")
    assert f"CREATE DATABASE {prepared}_$worker OWNER sahool_test TEMPLATE {prepared}" in run
    # The outbox file names its worker's database itself; every other file gets it from the plugin.
    outbox = "tests_v9/test_outbox_event_integrity_live.py" in call
    assert ("--database-per-worker" in call) != outbox


def test_the_plugin_gives_each_worker_the_database_of_its_name(tmp_path):
    (tmp_path / "test_x.py").write_text(
        "import os\n"
        "ADMIN, APP = os.environ['TEST_DATABASE_ADMIN_URL'], os.environ['TEST_DATABASE_URL']\n"
        "def test_a(worker_id):\n"
        "    assert (ADMIN, APP) == (f'postgresql://u:p@h:1/x_{worker_id}?a=b', f'postgresql://v@h/x_{worker_id}')\n",
        encoding="utf-8",
    )
    done = _pytest(
        *("-c", os.devnull, "-n", "2", "--dist", "each", "test_x.py"),
        *("-p", "tests_v9.required_passes", "--required-passes", "1", "--database-per-worker"),
        cwd=tmp_path,
        TEST_DATABASE_ADMIN_URL="postgresql://u:p@h:1/x?a=b",
        TEST_DATABASE_URL="postgresql://v@h/x",
    )
    assert done.returncode == 0 and "2 passed" in done.stdout, done.stdout + done.stderr


@pytest.mark.parametrize("workers", ["0", "2"])
@pytest.mark.parametrize(
    ("third", "required", "code"),
    [
        ("pass", 3, 0),
        ("pass", 4, 1),  # the shard collected less than expected
        ("__import__('pytest').skip('no broker')", 3, 1),
        ("raise AssertionError", 2, 1),  # enough passes do not hide a failure
    ],
)
def test_a_shard_that_passes_fewer_than_required_is_red(tmp_path, workers, third, required, code):
    (tmp_path / "test_x.py").write_text(
        f"def test_a(): pass\ndef test_b(): pass\ndef test_c(): {third}\n", encoding="utf-8"
    )
    plugin = ("-p", "tests_v9.required_passes", "--required-passes", str(required))
    done = _pytest("-c", os.devnull, "-n", workers, *plugin, "test_x.py", cwd=tmp_path)
    assert done.returncode == code, done.stdout + done.stderr
    assert ("REQUIRED_PASSES_MISSING" in done.stdout) == (code == 1 and required > 2), done.stdout
