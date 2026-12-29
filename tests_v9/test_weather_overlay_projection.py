"""Check the production grid aggregator without a database or provider."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import UUID

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
TENANT = UUID(int=1)


@pytest.fixture
def project(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    spec = importlib.util.spec_from_file_location(
        "test_grid_writer", ROOT / "services/weather-service/overlay_writer.py"
    )
    writer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(writer)
    return lambda rows: writer.aggregate(TENANT, "f", rows)


def grid():
    return [
        dict(
            location=bytes([cell]),
            cell_key=f"grid{cell}",
            hour=hour,
            temp_avg=15,
            humidity=70,
            wind_speed=2,
            precip_sum=cell,
            precip_prob=50,
            et0=0.25,
            delta_t=3,
        )
        for cell in (1, 2)
        for hour in range(24)
    ]


@pytest.mark.parametrize(
    "key,value",
    [
        ("temp_avg", True),
        ("temp_avg", "30"),
        ("temp_avg", float("nan")),
        ("humidity", 110),
        ("precip_sum", -1),
        ("et0", float("inf")),
        ("wind_speed", None),
        ("hour", 25),
        ("precip_prob", -1),
    ],
)
def test_invalid_input_is_not_a_forecast(project, key, value):
    rows = grid()
    rows[0][key] = value
    with pytest.raises(ValueError):
        project(rows)


def test_coverage_requires_each_cell_hour_once(project):
    rows = grid()
    for bad in ([], rows[:-1], rows + [rows[0]], [r | {"location": b"x"} for r in rows]):
        with pytest.raises(ValueError):
            project(bad)


def test_depth_is_not_multiplied_by_grid_count(project):
    result = project(grid())
    assert result["precipitation_sum_mm"] == 36
    assert result["et0_sum_mm"] == 6
    assert result["grid_cells_count"] == 2
    assert result["hours_evaluated"] == 24
    assert result["spatial_coverage"] is None
