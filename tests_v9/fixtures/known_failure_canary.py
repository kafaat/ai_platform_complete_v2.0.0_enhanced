"""A test that always fails. Not part of any suite.

scripts/ci/pytest_failure_canary_guard.py runs this file by its path and requires pytest to
report the failure and leave with status 1. The name matches neither ``test_*.py`` nor
``*_test.py``, so pytest collects it only when it is named outright, and nothing else
names it (tests_v9/test_pytest_failure_canary.py).
"""

from __future__ import annotations


def test_this_test_fails_on_purpose() -> None:
    raise AssertionError("known failure: pytest has to report it and leave with status 1")
