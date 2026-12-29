"""Check the production grid aggregator without a database or provider."""

from __future__ import annotations

import importlib.util
import re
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
            geometry_version=1,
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


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    monkeypatch.syspath_prepend(str(ROOT / "services/weather-service"))
    import overlay_worker

    return overlay_worker


def test_assignments_are_explicit_and_unique(worker):
    import json

    row = {"tenant": str(TENANT), "field": "demo", "source": "test-source"}
    assert worker.assignments(json.dumps([row])) == [(TENANT, "demo", "test-source")]
    for bad in (
        [],
        [row, row | {"source": "other"}],
        [row | {"tenant": str(UUID(int=0))}],
        [row | {"field": " "}],
        [row | {"source": None}],
        [row | {"user": "owner"}],
        [row | {"field": "f" * 51}],
        [row] * 501,
    ):
        with pytest.raises(ValueError):
            worker.assignments(json.dumps(bad))


def test_worker_freshness_and_malformed_status(worker):
    state = dict(inserted=0, already_recorded=1, failed=0, completed=100)
    state["issued"] = "1970-01-01T00:00:00+00:00"
    assert worker.healthy(state, 101, 10)
    assert worker.healthy(state | {"completed": 3599}, 3599.9, 300)
    assert not worker.healthy(state | {"completed": 3599}, 3600, 300)
    assert not worker.healthy(state | {"completed": 3601}, 3601, 300)
    for bad in (
        None,
        {},
        [],
        state | {"issued": None},
        state | {"issued": "1970-01-01T01:00:00+00:00"},
        state | {"completed": 200},
        state | {"completed": 1},
        state | {"completed": float("nan")},
        state | {"failed": 1},
        state | {"already_recorded": 0},
        state | {"inserted": True},
        state | {"failed": -1},
    ):
        assert not worker.healthy(bad, 101, 10)


def test_one_incomplete_field_does_not_abort_a_batch(worker, monkeypatch, caplog):
    import asyncio
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    now = datetime(2026, 1, 1, tzinfo=UTC)
    db = AsyncMock()
    db.fetchval.return_value = now
    handler = AsyncMock(side_effect=[ValueError("private"), "inserted", "already_recorded"])
    monkeypatch.setattr(worker, "project", handler)
    plan = [(TENANT, str(index), "source") for index in range(3)]
    result = asyncio.run(worker.cycle(db, plan))
    assert result == dict(issued=now.isoformat(), failed=1, inserted=1, already_recorded=1)
    assert "private" not in caplog.text
    assert handler.await_count == 3
    handler.assert_awaited_with(db, *plan[2], now)


@pytest.mark.parametrize("module", ["grid_import", "overlay_writer"])
def test_finish_requires_the_original_forecast_hour(worker, module):
    import importlib
    from datetime import UTC, datetime, timedelta

    verify = importlib.import_module(module).verify_finish
    issued = datetime(2026, 1, 1, tzinfo=UTC)
    verify(issued, issued)
    verify(issued, issued + timedelta(minutes=59))
    for finished in (issued - timedelta(seconds=1), issued + timedelta(hours=1)):
        with pytest.raises(ValueError, match="expired during"):
            verify(issued, finished)


@pytest.mark.parametrize("recorded_version", [None, 2])
def test_same_issue_replay_requires_same_field_geometry(worker, recorded_version):
    import overlay_writer

    previous = {"forecast_source": "source", "field_geometry_version": recorded_version}
    with pytest.raises(ValueError, match="geometry changed"):
        overlay_writer.verify_replay(previous, "source", 1)
    with pytest.raises(ValueError, match="different forecast"):
        overlay_writer.verify_replay(previous, "other", 1)
    overlay_writer.verify_replay(previous | {"field_geometry_version": 1}, "source", 1)


def test_worker_command_rejects_stale_health_and_missing_credentials(worker, monkeypatch, tmp_path):
    import json
    import sys
    from types import SimpleNamespace

    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: 120))
    monkeypatch.setattr(worker, "STATUS", tmp_path / "status.json")
    monkeypatch.setenv("WEATHER_OVERLAY_INTERVAL_SEC", "10")
    monkeypatch.setattr(sys, "argv", ["overlay_worker", "--health"])
    assert worker.main() == 1
    worker.STATUS.write_text("invalid", encoding="utf-8")
    assert worker.main() == 1
    state = {
        "issued": "1970-01-01T00:00:00+00:00",
        "inserted": 1,
        "already_recorded": 0,
        "failed": 0,
    }
    for completed, expected in ((69, 1), (70, 0), (121, 1)):
        worker.STATUS.write_text(json.dumps({**state, "completed": completed}), encoding="utf-8")
        assert worker.main() == expected
    monkeypatch.setenv("WEATHER_OVERLAY_INTERVAL_SEC", "9")
    with pytest.raises(SystemExit, match="interval"):
        worker.main()
    monkeypatch.setenv("WEATHER_OVERLAY_INTERVAL_SEC", "10")
    monkeypatch.setattr(sys, "argv", ["overlay_worker", "--once"])
    plan = [{"tenant": str(TENANT), "field": "f", "source": "a"}]
    monkeypatch.setenv("WEATHER_OVERLAY_PLAN", json.dumps(plan))
    monkeypatch.setenv("WEATHER_OVERLAY_DATABASE_URL", " ")
    with pytest.raises(ValueError, match="WEATHER_OVERLAY_DATABASE_URL"):
        worker.main()


def test_the_role_may_update_exactly_the_columns_the_writer_recomputes():
    """PostgreSQL asks for the right before any conflict: one missing column stops every write."""
    writer = (ROOT / "services/weather-service/overlay_writer.py").read_text(encoding="utf-8")
    roles = (ROOT / "scripts/deploy/weather_roles.psql").read_text(encoding="utf-8")
    recomputed = re.findall(r"^\s*(\w+)=EXCLUDED\.\1\b", writer, re.M)
    granted = re.search(
        r"GRANT UPDATE \(([^)]*)\) ON public\.field_weather_overlay TO sahool_weather_overlay",
        roles,
    )
    assert len(recomputed) > 20
    assert sorted(re.findall(r"\w+", granted[1])) == sorted(recomputed)
