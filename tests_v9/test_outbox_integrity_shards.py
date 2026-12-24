"""The outbox integrity step runs in two shards, and no case may fall between them.

The step was 566 s of a 45-minute job. ci.yml now runs its
file under xdist without one case, then that case alone. These tests collect the file with the
step's own arguments, and measure ``tests_v9/required_passes.py``, which makes a short shard red.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
FILE = "tests_v9/test_outbox_event_integrity_live.py"


def _pytest(*args: str, cwd: Path = ROOT, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TEST_", "OUTBOX_", "PYTEST_"))}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        cwd=cwd,
        env={**env, "PYTHONPATH": str(ROOT), **extra},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _collect(*selection: str) -> list[str]:
    done = _pytest("--collect-only", "-q", "-o", "addopts=", "-m", "integration", *selection)
    ids = [line for line in done.stdout.splitlines() if line.startswith(FILE + "::")]
    assert done.returncode == 0 and ids, done.stdout + done.stderr
    return ids


def _step() -> dict:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    (step,) = [
        s
        for s in workflow["jobs"]["integration-tests"]["steps"]
        if s.get("name", "").startswith("Outbox event integrity across a broker outage")
    ]
    return step


def _shards(run: str) -> list[list[str]]:
    lines = run.replace("\\\n", " ").splitlines()
    return [shlex.split(line) for line in lines if line.strip().startswith("pytest ")]


def _after(call: list[str], option: str) -> str:
    return call[call.index(option) + 1]


def test_the_shards_together_are_the_whole_file_once_and_their_floors_are_exact():
    together, alone = _shards(_step()["run"])
    apart = _after(together, "--deselect")
    first, second = _collect(FILE, "--deselect", apart), _collect(apart)
    assert apart in alone and FILE in together
    assert sorted(first + second) == sorted(_collect(FILE)), "a case runs twice or not at all"
    assert int(_after(together, "--required-passes")) == len(first)
    assert int(_after(alone, "--required-passes")) == len(second)
    for call in (together, alone):
        assert "tests_v9.required_passes" in call and "--cov-append" in call, call
        assert not {"||", "|", ";", "&", "-k"} & set(call), f"a red shard could go green: {call}"


def test_a_worker_never_uses_the_database_of_another(tmp_path):
    (tmp_path / "test_x.py").write_text(
        "from tests_v9 import test_outbox_event_integrity_live as m\n"
        "def test_a(worker_id):\n"
        "    assert m.ADMIN_DSN.endswith('/x_' + worker_id), m.ADMIN_DSN\n"
        "    assert m.APP_DSN.endswith('/y_' + worker_id), m.APP_DSN\n",
        encoding="utf-8",
    )
    done = _pytest(
        "-c",
        os.devnull,
        "-n",
        "1",
        "test_x.py",
        cwd=tmp_path,
        TEST_DATABASE_ADMIN_URL="postgresql://u:p@h:1/x",
        TEST_DATABASE_URL="postgresql://u:p@h:1/y",
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_each_worker_has_a_database_the_step_creates():
    run = _step()["run"]
    workers = re.search(r"for worker in ([^;]+);", run)[1].split()
    assert workers == [f"gw{n}" for n in range(int(_after(_shards(run)[0], "-n")))]
    assert "sahool_outbox_integrity_$worker OWNER sahool_test TEMPLATE" in run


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
