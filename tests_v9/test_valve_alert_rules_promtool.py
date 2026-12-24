"""The valve alerts of ``prometheus/alerts.yml`` evaluated by ``promtool`` (ADR-0048, addendum 4).

The scenarios are in ``prometheus/tests/valves.test.yml``. ``promtool`` is part of the Prometheus
release (2.53.0 in ``docker-compose.v9.yml``). Nothing is downloaded: without it the test is
skipped by name. It is marked ``integration`` because it needs that tool; the unit job, which allows
no new skip, does not run it. ``test_prometheus_target_contract.py`` reads the same rules there.

    PROMTOOL=/path/to/promtool pytest tests_v9/test_valve_alert_rules_promtool.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROMTOOL = os.getenv("PROMTOOL") or shutil.which("promtool")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not PROMTOOL, reason="promtool is not installed (put it on PATH or name it in PROMTOOL)"
    ),
]


def test_the_valve_alerts_behave_in_every_scenario():
    run = subprocess.run(
        [PROMTOOL, "test", "rules", str(ROOT / "prometheus/tests/valves.test.yml")],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
