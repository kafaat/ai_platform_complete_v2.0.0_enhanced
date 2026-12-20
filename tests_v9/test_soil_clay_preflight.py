"""Exercise the offline R6 screen with synthetic rows only."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "soil-service"))
try:
    from scripts.soil.clay_preflight import COLUMNS, check, run
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.unit


def _clay_sample(i):
    return dict(
        zip(
            COLUMNS,
            [
                "demo",
                "synthetic",
                "coffee",
                "S",
                "C",
                f"f{i}",
                f"v{i}",
                f"e{i}",
                "2026-03-01T10:00:00+03:00",
                "15.02",
                str(43 + i * 0.06),
                "5",
                "20",
                "hydrometer",
                "21",
                "demo-reviewer",
                "true",
            ],
            strict=True,
        )
    )


def test_clay_preflight_limits():
    assert not check([])["ready_for_owner_replay"]
    assert check([_clay_sample(i) for i in range(29)])["reason"] == "sample_count"
    assert check([_clay_sample(i) for i in range(30)])["ready_for_owner_replay"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("gps_accuracy_m", "51"),
        ("season_id", ""),
        ("method", "sieve"),
        ("governorate", "other"),
        ("field_id", "f1"),
        ("accepted", "false"),
        ("clay_pct", "nan"),
        ("depth_cm", "40"),
        ("evidence_id", "e1"),
        ("observed_at", "2022-01-01"),
        ("reviewer_id", ""),
        ("validation_id", "v1"),
    ],
)
def test_clay_preflight_bad_row(key, value):
    rows = [_clay_sample(i) for i in range(30)]
    rows[0][key] = value
    assert not check(rows)["ready_for_owner_replay"]


def test_clay_preflight_repeated_location_requires_review():
    rows = [_clay_sample(i) for i in range(30)]
    rows[1]["longitude"] = rows[0]["longitude"] + "0"
    assert check(rows)["reason"] == "duplicate_location_review"


def test_clay_preflight_replay_does_not_imply_acceptance():
    result = check([_clay_sample(i) for i in range(30)])
    assert result["ready_for_owner_replay"]
    assert not result["metric_gate_passed"]
    assert "clay_pct:r2" in result["failed_gates"]


def test_clay_preflight_buffer_exhaustion():
    rows = [_clay_sample(i) for i in range(30)]
    for i, row in enumerate(rows):
        row["latitude"] = str(15.05 + (1 if i % 2 else -1) * 0.00001)
        row["longitude"] = str(43.05 + (i - 15) * 0.00001)
    assert "buffer" in check(rows)["reason"]


def test_clay_preflight_gradient_passes_metrics():
    rows = [_clay_sample(i) for i in range(30)]
    for i, row in enumerate(rows):
        row["clay_pct"] = str(10 + i)
    result = check(rows)
    assert result["metric_gate_passed"] and result["ready_for_owner_replay"]
    assert result["failed_gates"] == []
    assert result["production_accepted"] is False


def test_clay_preflight_csv_contract(tmp_path):
    path = tmp_path / "input.csv"
    path.write_text("bad\n", encoding="utf-8")
    assert run(path)["reason"] == "invalid_header"
    header = ",".join(COLUMNS) + "\n"
    path.write_text(header, encoding="utf-8-sig")
    assert run(path)["reason"] == "empty"
    row = ",".join(_clay_sample(0).values())
    path.write_text(header + row + ",extra\n", encoding="utf-8")
    assert run(path)["reason"] == "incomplete_or_invalid"
    path.write_text(
        header + "".join(",".join(_clay_sample(i).values()) + "\n" for i in range(30)),
        encoding="utf-8-sig",
    )
    assert run(path)["ready_for_owner_replay"]
