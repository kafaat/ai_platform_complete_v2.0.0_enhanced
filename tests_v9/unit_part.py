"""``-p tests_v9.unit_part --unit-part 1/2 --unit-part-record FILE``: run one part of the suite.

CI runs the unit suite in two jobs. The part of a file follows from its path alone, so a new file
belongs to exactly one part without being listed anywhere, and a file is never divided. The record
names every test the marker selected and every test this part kept;
``scripts/ci/unit_parts_guard.py`` compares the records of both parts with their JUnit reports.
"""

from __future__ import annotations

import json
import re
import zlib
from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption("--unit-part", required=True, metavar="K/N")
    parser.addoption("--unit-part-record", required=True, metavar="FILE")


def _part(value: str) -> tuple[int, int]:
    found = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", value)
    if not found or int(found[2]) < 2 or int(found[1]) > int(found[2]):
        raise pytest.UsageError(f"--unit-part {value!r}: expected K/N with N >= 2 and K <= N")
    return int(found[1]), int(found[2])


def pytest_configure(config):
    _part(config.getoption("--unit-part"))


@pytest.hookimpl(trylast=True)  # after ``-m`` has made its selection
def pytest_collection_modifyitems(config, items):
    part, parts = _part(config.getoption("--unit-part"))
    selected = [item.nodeid for item in items]
    kept, left = [], []
    for item in items:
        path = item.nodeid.split("::", 1)[0]
        mine = zlib.crc32(path.encode("utf-8")) % parts == part - 1
        (kept if mine else left).append(item)
    if left:
        config.hook.pytest_deselected(items=left)
    items[:] = kept
    worker = getattr(config, "workerinput", {}).get("workerid", "gw0")
    if worker == "gw0":  # xdist refuses workers that collect differently, so one speaks for all
        record = {
            "part": f"{part}/{parts}",
            "selected": selected,
            "kept": [item.nodeid for item in kept],
        }
        target = Path(config.rootpath, config.getoption("--unit-part-record"))
        target.write_text(json.dumps(record), encoding="utf-8")
