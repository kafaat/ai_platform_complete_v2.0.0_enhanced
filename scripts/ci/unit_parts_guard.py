#!/usr/bin/env python3
"""The parts of the unit suite, run in separate jobs, together ran every selected test once.

Each part (``tests_v9/unit_part.py``) records the tests its marker selected and those it kept, and
writes a JUnit report. BLOCKED when a part is absent or given twice, when the parts did not start
from the same selection, when a test is in no part or in two, or when a report holds another
number of tests than its part kept.

    python scripts/ci/unit_parts_guard.py --part unit-part-1.json=unit-par-1.xml \\
        --part unit-part-2.json=unit-par-2.xml
Exit 0 when the parts are complete, 1 when they are not, 2 on unreadable input.
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")


def problems(parts: list[tuple[dict, int]]) -> list[str]:
    found = []
    names = sorted(record["part"] for record, _ in parts)
    total = len(parts)
    if total < 2 or names != [f"{k}/{total}" for k in range(1, total + 1)]:
        found.append(f"these are not all the parts of one suite: {names}")
    selected = sorted(parts[0][0]["selected"])
    if not selected:
        found.append("no test was selected")
    for record, reported in parts:
        if sorted(record["selected"]) != selected:
            found.append(f"part {record['part']} started from another selection of tests")
        if reported != len(record["kept"]):
            found.append(
                f"part {record['part']} kept {len(record['kept'])} tests and reported {reported}"
            )
    times = Counter(node for record, _ in parts for node in record["kept"])
    wanted = Counter(selected)
    if times != wanted:
        lost, extra = wanted - times, times - wanted
        found += [f"in no part: {node}" for node in sorted(lost)[:20]]
        found += [f"in more than one part: {node}" for node in sorted(extra)[:20]]
        found.append(f"{lost.total()} tests in no part, {extra.total()} more than once")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--part", action="append", required=True, metavar="RECORD=JUNIT")
    args = parser.parse_args(argv)
    parts = []
    try:
        for pair in args.part:
            record, report = pair.rsplit("=", 1)
            document = json.loads(Path(record).read_text(encoding="utf-8"))
            cases = ET.parse(report).getroot().iter("testcase")
            parts.append((document, sum(1 for _ in cases)))
        found = problems(parts)
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        print(f"UNIT_PARTS_UNREADABLE: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if found:
        print("UNIT_PARTS_BLOCKED:\n  " + "\n  ".join(found))
        return 1
    print(f"UNIT_PARTS_OK: {len(parts[0][0]['selected'])} tests, each in one of {len(parts)} parts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
