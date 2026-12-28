#!/usr/bin/env python3
"""A test that fails has to fail pytest in this job: run one that does, and require it.

Every test step trusts one thing no reading of its workflow shows: that the ``pytest`` it
starts is pytest, and that a failure it finds reaches the exit status. A module at the
repository root named ``pytest.py`` or ``pluggy.py`` is imported in pytest's place by
``python -m pytest``, because the root is first on ``sys.path`` there, and one line in it,
``raise SystemExit(0)``, ends every such command with status 0 before a single test ran
(lab receipt 1976-v6 on PR 1976, X01 and X07). A hook in a ``conftest.py`` that rewrites
every result does the same from inside pytest, and so does another program first on PATH
under pytest's or python's name. tests_v9/test_service_local_tests_are_wired.py reads the
workflows and names this class as one it cannot see: planted in the tree, it would turn
that guard green with everything else.

So this runs tests_v9/fixtures/known_failure_canary.py, one test that always fails, from
the repository root by each command in COMMANDS, and requires what pytest gives for it:
exit status 1, and a last line that counts exactly one failed test and nothing else.

Which commands. Both spellings the test steps use, ``pytest`` and ``python -m pytest``,
each bare and each with the options of those steps that make pytest load more modules:
``--cov`` brings in coverage, and ``-n auto`` brings in xdist, which loads ``psutil`` to
count processors. A ``coverage.py`` or a ``psutil.py`` at the root ended the steps that
pass those options with status 0 and left a canary without them green (lab receipt
1989-v1, T15, T16 and T20). One command more loads the plugin of the two unit parts, for a
hook in that file does the same (review of PR 2174, N1). The steps' other options are left out on purpose: they choose
tests (``-m``), write files a later step reads (``--junitxml``, ``--cov-report=xml``) or
fail for another reason (``--cov-fail-under``). tests_v9/test_pytest_failure_canary.py
reads the steps and fails when one of them carries an option that is neither here nor
among those. Coverage data goes to a directory of its own, so the job's ``.coverage`` is
not touched. Anything else fails the step: status 0 (the failure was hidden), another
status (pytest did not get as far as the test), a last line that counts no failure or
counts other tests too.

Its own process. The same things reach this script when it is run as ``python x.py``: a
``re.py`` beside it is imported in place of the standard one, since the script's directory
is first on ``sys.path``, and a ``sitecustomize`` or a ``.pth`` file can register an exit
hook that ends the process with status 0 after the error was printed (hospital verdict on
PR 1989 at 16618e86, S2 and S1). So the step runs it as ``python -I -S``, which leaves the
script's directory, the ``PYTHON*`` variables and ``site`` out of this process and not out
of the pytest runs it starts; and the last line it prints, SENTINEL with the number of
commands, is printed only when every command reported the failure. The step compares that
line in the shell, so status 0 alone does not pass it.

What this does not see. It runs where a job calls it and says nothing of jobs that do not.
A module that only an option outside COMMANDS would load is not looked for, and a pytest
option that turns a warning into an error (``-W error``) fails this on a sound tree.
It sees the tree and the interpreter as they are when its step runs, so it belongs after
the test steps it speaks for. And a replacement that lets this one file fail and hides the
others, or that tells this process from a step's own, passes: a canary shows that failing
is possible, not that every failure is reported.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASE = "tests_v9/fixtures/known_failure_canary.py"
# Given to every command. The colour is switched off so that FORCE_COLOR or PY_COLORS in a
# job does not put escape codes in the last line.
OPTIONS = ("-q", "-p", "no:cacheprovider", "--color=no")
# What the test steps pass that makes pytest load more modules.
PARALLEL = ("-n", "auto", "--maxprocesses=4")
COVERED = ("--cov=services", "--cov-append", "--cov-report=")
# The repository's own plugin, which the two parts of the unit suite load: a hook in it that turns
# failures into passes hides them all. CASE belongs to part 1; the record goes nowhere.
PLUGIN = ("-p", "tests_v9.unit_part", "--unit-part=1/2", "--unit-part-record=/dev/null")
# The two spellings the test steps use, found on PATH as a step finds them; each bare, and
# each with what the steps of that spelling add.
COMMANDS = (
    ("pytest",),
    ("pytest", *PARALLEL, *COVERED),
    ("python", "-m", "pytest"),
    ("python", "-m", "pytest", *COVERED),
    ("pytest", *PARALLEL, *COVERED, *PLUGIN),
)
# pytest's last line for one failed test: bare under -q, between rules otherwise.
# Printed last, with the number of commands, when each of them reported the failure.
SENTINEL = "CANARY_OK"
SUMMARY = re.compile(r"=* ?1 failed(?:, \d+ warnings?)? in \d+\.\d+s(?: \(\d+:\d+:\d+\))? ?=*")


def verdict(status: int, output: str) -> str | None:
    """What is wrong with a run of the failing test; None when pytest reported it."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    if status != 1:
        return f"exit status {status}, where one failed test gives 1"
    if not SUMMARY.fullmatch(last):
        return f"last line {last!r} does not count exactly one failed test"
    return None


def main() -> int:
    with tempfile.TemporaryDirectory() as scratch:
        return run(os.environ | {"COVERAGE_FILE": str(Path(scratch) / ".coverage")})


def run(environment: dict[str, str]) -> int:
    wrong = 0
    for command in COMMANDS:
        line = [*command, *OPTIONS, CASE]
        shown = " ".join(line)
        try:
            done = subprocess.run(
                line,
                cwd=ROOT,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"::error::failure canary: `{shown}` did not run: {error}")
            wrong += 1
            continue
        problem = verdict(done.returncode, done.stdout)
        if problem is None:
            print(f"failure canary: `{shown}` reported the failing test (status 1)")
            continue
        wrong += 1
        print(done.stdout)
        print(
            f"::error::failure canary: `{shown}` on a test that always fails: {problem}. "
            "A failing test would not fail this job."
        )
    if wrong:
        return 1
    print(f"{SENTINEL} {len(COMMANDS)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
