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
the repository root by each command the test steps use (COMMANDS), and requires what
pytest gives for it: exit status 1, and a last line that counts exactly one failed test
and nothing else. Anything else fails the step: status 0 (the failure was hidden), another
status (pytest did not get as far as the test), a last line that counts no failure or
counts other tests too.

What this does not see. It runs where a job calls it and says nothing of jobs that do not.
It sees the tree and the interpreter as they are when its step runs, so it belongs after
the test steps it speaks for. And a replacement that lets this one file fail and hides the
others, or that tells this process from a step's own, passes: a canary shows that failing
is possible, not that every failure is reported.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CASE = "tests_v9/fixtures/known_failure_canary.py"
# The two spellings the test steps use; found on PATH, as a step finds them.
COMMANDS = (("pytest",), ("python", "-m", "pytest"))
OPTIONS = ("-q", "-p", "no:cacheprovider")
# pytest's last line for one failed test: bare under -q, between rules otherwise.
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
    wrong = 0
    for command in COMMANDS:
        line = [*command, *OPTIONS, CASE]
        shown = " ".join(line)
        try:
            done = subprocess.run(
                line,
                cwd=ROOT,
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
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
