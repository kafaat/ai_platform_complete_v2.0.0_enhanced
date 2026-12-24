"""``-p tests_v9.required_passes --required-passes N``: the run fails with fewer than N passes.

For a certification step split into several pytest calls or xdist workers: a shard that collects
less, skips, or loses a worker is red although every test it did run passed. Under xdist the
controller decides, on the reports of all its workers.
"""

from __future__ import annotations

import pytest


def pytest_addoption(parser):
    parser.addoption("--required-passes", type=int, required=True, metavar="N")


def pytest_configure(config):
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_RequiredPasses(config.getoption("--required-passes")))


class _RequiredPasses:
    def __init__(self, required: int):
        self.required = required
        self.passed: set[str] = set()

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and report.passed and not hasattr(report, "wasxfail"):
            self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session):
        if len(self.passed) < self.required and session.exitstatus in (
            pytest.ExitCode.OK,
            pytest.ExitCode.NO_TESTS_COLLECTED,
        ):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter):
        got = f"required passes: {len(self.passed)} of at least {self.required}"
        short = len(self.passed) < self.required
        terminalreporter.line(f"REQUIRED_PASSES_MISSING: {got}" if short else got, red=short)
