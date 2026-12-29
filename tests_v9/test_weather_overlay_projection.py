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


@pytest.fixture
def weather_session(worker, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    conn = MagicMock()
    for method in ("execute", "executemany", "fetch", "fetchval", "fetchrow", "close"):
        setattr(conn, method, AsyncMock())
    monkeypatch.setattr(worker.asyncpg, "connect", AsyncMock(return_value=conn))
    return conn


@pytest.mark.parametrize("outcome", ["inserted", "already_recorded", "changed", "forbidden"])
def test_worker_one_shot_health_tracks_projection(
    worker, weather_session, outcome, monkeypatch, tmp_path, capsys
):
    import json
    import sys
    from datetime import UTC, datetime
    from types import SimpleNamespace

    issued = datetime(2026, 1, 1, tzinfo=UTC)
    clock = SimpleNamespace(time=lambda: issued.timestamp() + 30)
    monkeypatch.setattr(worker, "time", clock)
    monkeypatch.setattr(worker, "STATUS", tmp_path / "status.json")
    monkeypatch.setattr(sys, "argv", ["overlay_worker", "--health"])
    monkeypatch.setenv("WEATHER_OVERLAY_INTERVAL_SEC", "300")
    monkeypatch.setenv("WEATHER_OVERLAY_DATABASE_URL", "postgresql://test.invalid/db")
    plan = [{"tenant": str(TENANT), "field": "f", "source": "source"}]
    monkeypatch.setenv("WEATHER_OVERLAY_PLAN", json.dumps(plan))
    worker.STATUS.write_text("invalid json")
    assert worker.main() == 1

    conn = weather_session
    conn.fetch.return_value = grid()
    conn.fetchrow.return_value = {"forecast_source": "source", "field_geometry_version": 1}
    inserted = None if outcome == "already_recorded" else 1
    current_version = 2 if outcome == "changed" else 1
    conn.fetchval.side_effect = [
        outcome == "forbidden",
        issued,
        issued,
        inserted,
        current_version,
        issued,
    ]
    monkeypatch.setattr(sys, "argv", ["overlay_worker", "--once"])
    if outcome == "forbidden":
        with pytest.raises(RuntimeError, match="restricted role"):
            worker.main()
        conn.close.assert_awaited_once()
        conn.fetch.assert_not_awaited()
        assert not worker.STATUS.exists()
        return

    assert worker.main() == int(outcome == "changed")
    conn.close.assert_awaited_once()
    assert worker.asyncpg.connect.await_args.kwargs["ssl"] == "verify-full"
    assert conn.execute.await_args.args[1] == str(TENANT)
    state = json.loads(worker.STATUS.read_text())
    assert state == json.loads(capsys.readouterr().out)
    assert state["issued"] == issued.isoformat()
    assert state["failed" if outcome == "changed" else outcome] == 1
    assert not worker.STATUS.with_suffix(".pending").exists()
    if outcome == "changed":
        assert conn.transaction.return_value.__aexit__.await_args.args[0] is ValueError
    monkeypatch.setattr(sys, "argv", ["overlay_worker", "--health"])
    assert worker.main() == int(outcome == "changed")
    clock.time = lambda: issued.timestamp() + 661
    assert worker.main() == 1


@pytest.mark.parametrize("case", ["first", "replay", "conflict", "expired", "unregistered"])
def test_grid_import_checks_persisted_batch_before_commit(weather_session, monkeypatch, case):
    import asyncio
    import io
    import json
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    import grid_import

    issued = datetime(2026, 1, 1, tzinfo=UTC)
    observations = {
        "temperature_2m_c": 22,
        "humidity_percent": 70,
        "wind_speed_10m_ms": 3,
        "precipitation_mm": 1,
        "precipitation_probability": 60,
        "et0_mm": 0.25,
        "delta_t_c": 4,
    }
    hours = [dict(observations, time=f"2026-01-01T{i:02d}:00:00Z") for i in range(24)]
    cell = {"grid_id": "a", "lat": 12, "lon": 45, "hours": hours}
    raw = json.dumps({"source": "src", "issued": "2026-01-01T00:00:00Z", "cells": [cell]})
    stdin = SimpleNamespace(buffer=io.BytesIO(raw.encode()))
    monkeypatch.setattr(grid_import, "sys", SimpleNamespace(stdin=stdin))
    monkeypatch.setenv("WEATHER_GRID_SOURCE", "src")
    monkeypatch.setenv("WEATHER_GRID_DATABASE_URL", "postgresql://test.invalid/db")
    conn = weather_session
    registered = [{"grid_id": "a", "lat": 12, "lon": 45, "consistent": True}]
    rows = [("a", issued + timedelta(hours=i), 22, 70, 3, 1, 60, 0.25, 4) for i in range(24)]
    finished = issued + timedelta(hours=1) if case == "expired" else issued
    conn.fetchval.side_effect = [True, issued, finished]
    conn.fetch.side_effect = [
        [] if case == "unregistered" else registered,
        rows if case == "replay" else [],
        rows[:-1] if case == "conflict" else rows,
    ]
    errors = {
        "conflict": "conflicting forecast",
        "expired": "expired during import",
        "unregistered": "complete registered grid",
    }
    if case in errors:
        with pytest.raises(ValueError, match=errors[case]):
            asyncio.run(grid_import.run())
        assert conn.transaction.return_value.__aexit__.await_args.args[0] is ValueError
    else:
        result = asyncio.run(grid_import.run())
        assert result["observations"] == 24
        assert result["inserted"] == (0 if case == "replay" else 24)
    if case in {"replay", "unregistered"}:
        conn.executemany.assert_not_awaited()
    else:
        assert conn.executemany.await_args.args[1] == [("src", issued, *row) for row in rows]
    conn.close.assert_awaited_once_with(timeout=5)
