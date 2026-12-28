"""The unit suite runs in two jobs; together they must run what one job ran, once each."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import unit_parts_guard as guard  # noqa: E402

sys.path.pop(0)


def _suite(folder: Path, files: int = 12) -> Path:
    (folder / "tests_v9").mkdir(parents=True)
    source = (ROOT / "tests_v9/unit_part.py").read_text(encoding="utf-8")
    (folder / "tests_v9/unit_part.py").write_text(source, encoding="utf-8")
    (folder / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    unit: u\n    tree_writer: t\n", encoding="utf-8"
    )
    for number in range(files):
        (folder / f"test_sample_{number}.py").write_text(
            "import pytest\n"
            "@pytest.mark.unit\n@pytest.mark.parametrize('n', [1, 2])\n"
            "def test_a(n):\n    pass\n"
            "@pytest.mark.unit\n@pytest.mark.tree_writer\ndef test_w():\n    pass\n"
            "def test_unmarked():\n    pass\n",
            encoding="utf-8",
        )
    return folder


def _run(folder: Path, part: int, *more: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    return subprocess.run(  # noqa: S603
        [
            *(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"),
            *("-m", "unit and not tree_writer", "-p", "tests_v9.unit_part"),
            *(f"--unit-part={part}/2", f"--unit-part-record=part-{part}.json"),
            *(f"--junitxml=part-{part}.xml", *more),
        ],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _check(folder: Path) -> int:
    pairs = [f"part-{n}.json={folder}/part-{n}.xml" for n in (1, 2)]
    return guard.main([f"--part={folder}/{pair}" for pair in pairs])


@pytest.mark.parametrize("workers", [(), ("-n", "2")])
def test_the_two_parts_run_every_selected_test_once(tmp_path, workers) -> None:
    folder = _suite(tmp_path / "s")
    kept = []
    for part in (1, 2):
        done = _run(folder, part, *workers)
        assert done.returncode == 0, done.stdout + done.stderr
        record = json.loads((folder / f"part-{part}.json").read_text(encoding="utf-8"))
        assert len(record["selected"]) == 24
        kept.append(set(record["kept"]))
    assert kept[0] and kept[1] and not kept[0] & kept[1]
    assert kept[0] | kept[1] == set(record["selected"])
    assert _check(folder) == 0


def test_a_file_is_never_divided_between_the_parts(tmp_path) -> None:
    """Module fixtures and tests that build on one another stay together."""
    folder = _suite(tmp_path / "s")
    files = []
    for part in (1, 2):
        assert _run(folder, part).returncode == 0
        record = json.loads((folder / f"part-{part}.json").read_text(encoding="utf-8"))
        files.append({node.split("::")[0] for node in record["kept"]})
    assert not files[0] & files[1]


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/1", "x", "1/2/3", ""])
def test_a_part_that_does_not_exist_is_refused(tmp_path, value) -> None:
    folder = _suite(tmp_path / "s", files=1)
    done = _run(folder, 1, f"--unit-part={value}")
    assert done.returncode == pytest.ExitCode.USAGE_ERROR, done.stdout + done.stderr


@pytest.mark.parametrize(
    "damage", ["same-part", "lost-test", "other-selection", "not-run", "missing", "empty"]
)
def test_an_incomplete_pair_of_parts_is_refused(tmp_path, damage) -> None:
    folder = _suite(tmp_path / "s")
    for part in (1, 2):
        assert _run(folder, part).returncode == 0
    assert _check(folder) == 0
    path = folder / "part-2.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    if damage == "same-part":
        path.write_text((folder / "part-1.json").read_text(encoding="utf-8"), encoding="utf-8")
        report = (folder / "part-1.xml").read_text(encoding="utf-8")
        (folder / "part-2.xml").write_text(report, encoding="utf-8")
    elif damage == "lost-test":
        record["kept"].pop()
        path.write_text(json.dumps(record), encoding="utf-8")
    elif damage == "other-selection":
        record["selected"].append("test_new.py::test_x")
        path.write_text(json.dumps(record), encoding="utf-8")
    elif damage == "not-run":
        report = (folder / "part-2.xml").read_text(encoding="utf-8")
        start = report.index("<testcase")
        end = report.index("/>", start) + 2
        (folder / "part-2.xml").write_text(report[:start] + report[end:], encoding="utf-8")
    elif damage == "missing":
        path.unlink()
    else:
        for part in (1, 2):
            (folder / f"part-{part}.json").write_text(
                json.dumps({"part": f"{part}/2", "selected": [], "kept": []}), encoding="utf-8"
            )
    assert _check(folder) != 0


def test_one_part_alone_is_refused(tmp_path) -> None:
    folder = _suite(tmp_path / "s")
    assert _run(folder, 1).returncode == 0
    assert guard.main([f"--part={folder}/part-1.json={folder}/part-1.xml"]) != 0


def _record(part: str, kept: str, selected: str = "abcd") -> tuple[dict, int]:
    return {"part": part, "selected": list(selected), "kept": list(kept)}, len(kept)


def test_complete_records_have_no_problem() -> None:
    assert guard.problems([_record("1/2", "ab"), _record("2/2", "cd")]) == []


def test_a_run_that_selected_nothing_is_refused_by_name() -> None:
    nothing = [_record("1/2", "", ""), _record("2/2", "", "")]
    assert guard.problems(nothing) == ["no test was selected"]


@pytest.mark.parametrize("reported", [1, 3])
def test_a_part_that_reported_another_number_than_it_kept_is_refused(reported) -> None:
    first, (second, _) = _record("1/2", "ab"), _record("2/2", "cd")
    found = guard.problems([first, (second, reported)])
    assert found == [f"part 2/2 kept 2 tests and reported {reported}"]


def test_a_test_in_no_part_or_in_two_is_named() -> None:
    lost = guard.problems([_record("1/2", "ab"), _record("2/2", "c")])
    assert lost == ["in no part: d", "1 tests in no part, 0 more than once"]
    twice = guard.problems([_record("1/2", "ab"), _record("2/2", "bcd")])
    assert twice == ["in more than one part: b", "0 tests in no part, 1 more than once"]


@pytest.mark.parametrize("names", [("1/2",), ("1/2", "1/2"), ("1/3", "2/3"), ("1/2", "2/3")])
def test_parts_that_are_not_all_the_parts_are_refused_even_with_every_test(names) -> None:
    kept = ("abcd",) if len(names) == 1 else ("ab", "cd")
    (found,) = guard.problems([_record(n, k) for n, k in zip(names, kept, strict=True)])
    assert found.startswith("these are not all the parts")
