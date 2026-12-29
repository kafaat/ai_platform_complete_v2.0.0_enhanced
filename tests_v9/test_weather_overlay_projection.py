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


@pytest.mark.parametrize("replay", [False, True])
def test_projection_rejects_an_hour_boundary_inside_the_transaction(worker, replay):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock, MagicMock

    issued = datetime(2026, 1, 1, tzinfo=UTC)
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetch = AsyncMock(return_value=grid())
    write = [None, "source"] if replay else [issued]
    conn.fetchval = AsyncMock(side_effect=[issued, *write, issued + timedelta(hours=1)])
    with pytest.raises(ValueError, match="expired during projection"):
        asyncio.run(worker.project(conn, TENANT, "f", "source", issued))
    assert conn.transaction.return_value.__aexit__.call_args.args[0] is ValueError


@pytest.mark.parametrize("replay", [False, True])
def test_grid_import_rolls_back_after_hour_boundary(worker, replay):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock, MagicMock

    import grid_import

    issued = datetime(2026, 1, 1, tzinfo=UTC)
    locations = {"cell": (15.0, 45.0)}
    records = [("cell", issued + timedelta(hours=h), 20, 50, 2, 0, 0, 0.1, 3) for h in range(24)]
    registered = [dict(grid_id="cell", lat=15.0, lon=45.0, consistent=True)]
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.executemany = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=[True, issued, issued + timedelta(hours=1)])
    rows = [registered, records] if replay else [registered, [], records]
    conn.fetch = AsyncMock(side_effect=rows)
    with pytest.raises(ValueError, match="expired during import"):
        asyncio.run(grid_import.ingest(conn, "source", (issued, locations, records)))
    assert conn.transaction.return_value.__aexit__.call_args.args[0] is ValueError
    assert conn.executemany.await_count == int(not replay)
