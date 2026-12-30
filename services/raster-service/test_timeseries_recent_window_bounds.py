"""PERF-02 — a recent-window or current-value read does not read the field's whole archive.

``/v1/fields/{id}/timeseries`` with no ``dates`` read every stored scene, and the vegetation
service then kept 45 days of the answer (or one point). The route now accepts ``since`` and
``latest`` and caps discovered dates; these are the two helpers that decide what is read.
"""

from __future__ import annotations

import asyncio
import os

import pytest
import raster_http_policy as policy
from fastapi import HTTPException

pytestmark = pytest.mark.unit

ARCHIVE = [f"2026-{m:02d}-{d:02d}" for m in range(1, 11) for d in (5, 15, 25)]


def _read(readable, seen):
    async def read_point(day):
        seen.append(day)
        return {"datetime": day} if day in readable else None

    return read_point


def test_since_keeps_only_the_window_and_rejects_a_malformed_date():
    assert policy.bound_discovered(set(ARCHIVE), "2026-09-10") == [
        "2026-09-15",
        "2026-09-25",
        "2026-10-05",
        "2026-10-15",
        "2026-10-25",
    ]
    assert policy.bound_discovered(set(ARCHIVE)) == ARCHIVE
    with pytest.raises(HTTPException) as bad:
        policy.bound_discovered(set(ARCHIVE), "last week")
    assert bad.value.status_code == 422


def test_discovered_dates_are_capped_at_the_newest_maximum(monkeypatch):
    monkeypatch.setattr(policy, "TIMESERIES_MAX_DATES", 4)
    assert policy.bound_discovered(set(ARCHIVE)) == ARCHIVE[-4:]


def test_latest_one_reads_one_scene_when_the_newest_is_readable():
    seen: list[str] = []
    points = asyncio.run(policy.latest_points(ARCHIVE, _read(set(ARCHIVE), seen), 1))
    assert points == [{"datetime": "2026-10-25"}] and seen == ["2026-10-25"]


def test_latest_one_falls_back_past_unreadable_newest_scenes():
    # Reading everything and taking the last readable point gave 2026-10-05; so must this.
    seen: list[str] = []
    readable = set(ARCHIVE) - {"2026-10-25", "2026-10-15"}
    points = asyncio.run(policy.latest_points(ARCHIVE, _read(readable, seen), 1))
    assert points == [{"datetime": "2026-10-05"}]
    assert seen == ["2026-10-25", "2026-10-15", "2026-10-05"]


def test_without_latest_every_date_is_read_in_order_as_before():
    seen: list[str] = []
    readable = set(ARCHIVE[::2])
    points = asyncio.run(policy.latest_points(ARCHIVE, _read(readable, seen), None))
    assert seen == ARCHIVE and [p["datetime"] for p in points] == ARCHIVE[::2]


def test_an_archive_entirely_outside_the_window_is_not_reported_as_never_processed():
    assert (
        policy.no_series("f1", "NDVI", [], {"archived_dates": 30})["imagery_outside_window"] is True
    )
    assert (
        policy.no_series("f1", "NDVI", [], {"archived_dates": 0})["imagery_outside_window"] is False
    )
    assert (
        policy.no_series("f1", "NDVI", ["2026-10-25"], {"archived_dates": 30})[
            "imagery_outside_window"
        ]
        is False
    )


def test_a_capped_answer_says_it_is_truncated_and_how_to_read_the_older_slice(monkeypatch):
    """Review R-P03: 366 of 400 dates came back looking like the whole archive."""
    monkeypatch.setattr(policy, "TIMESERIES_MAX_DATES", 12)
    newest, window = policy.discovered_window(set(ARCHIVE))
    assert newest == ARCHIVE[-12:]
    assert window == {
        "archived_dates": 30,
        "dates_in_range": 30,
        "dates_selected": 12,
        "from": ARCHIVE[-12],
        "to": ARCHIVE[-1],
        "truncated": True,
        "next_before": ARCHIVE[-12],
    }
    # Following next_before walks the archive oldest-ward with no gap and no repeat.
    walked, cursor = list(newest), window["next_before"]
    while cursor:
        older, window = policy.discovered_window(set(ARCHIVE), before=cursor)
        walked, cursor = older + walked, window["next_before"]
    assert walked == ARCHIVE
    assert window["truncated"] is False


def test_an_answer_that_fits_the_cap_is_not_marked_truncated():
    selected, window = policy.discovered_window(set(ARCHIVE), "2026-09-10")
    assert len(selected) == 5 and window["truncated"] is False
    assert window["next_before"] is None and window["archived_dates"] == 30
    with pytest.raises(HTTPException) as bad:
        policy.discovered_window(set(ARCHIVE), before="yesterday")
    assert (bad.value.status_code, bad.value.detail) == (
        422,
        "invalid_before: expected YYYY-MM-DD",
    )


@pytest.mark.parametrize("date_source", ["memory", "database"])
@pytest.mark.parametrize(
    ("raw_index", "stored_index", "display_label"),
    [
        pytest.param("", "ndvi", "ndvi", id="empty"),
        pytest.param(" ", "ndvi", "ndvi", id="space"),
        pytest.param("\t \n", "ndvi", "ndvi", id="whitespace"),
        pytest.param(" NDVI ", "ndvi", "ndvi", id="canonical"),
        pytest.param(" Soil-Salinity ", "ndsi", "salinity", id="salinity-alias"),
        pytest.param(" MOISTURE ", "ndmi", "moisture", id="moisture-alias"),
    ],
)
def test_index_normalization_keeps_discovered_dates_reachable(
    monkeypatch, date_source, raw_index, stored_index, display_label
):
    """One normalization must retain the archive for blank indices and supported aliases."""
    from contextvars import ContextVar

    import db_persist
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import fields

    layer = {
        "field_id": "field-1",
        "tenant_id": "tenant-1",
        "index": stored_index,
        "cog_url": "s3://rasters/field-1/scene.tif",
        "acquisition_date": "2026-10-25",
    }
    monkeypatch.setattr(fields, "_layers", {"scene": layer} if date_source == "memory" else {})
    monkeypatch.setattr(
        fields, "_field_layers", {"field-1": ["scene"]} if date_source == "memory" else {}
    )
    monkeypatch.setattr(fields, "_REQ_TENANT", ContextVar("test_tenant", default="tenant-1"))

    async def allow_field(field_id):
        assert field_id == "field-1"

    async def asset_dates(field_id, index_name, tenant_id=None, *, required=False, **window):
        key = (field_id, index_name, tenant_id)
        catalog = {("field-1", stored_index, "tenant-1"): ["2026-10-25"]}
        return catalog.get(key, []) if date_source == "database" else []

    async def real_grid(field_id, index, date, grid, *, required):
        if (field_id, index, date) != ("field-1", stored_index, "2026-10-25"):
            return None
        return {
            "field_id": field_id,
            "index": index,
            "date": date,
            "real_data": True,
            "stats": {"mean": 0.5},
            "valid_pixel_ratio": 0.9,
            "coverage_ratio": 0.95,
            "cloud_pct": 10.0,
            "grid_identity": None,
            "indicator_product": None,
        }

    monkeypatch.setattr(fields, "_require_field_tenant", allow_field)
    monkeypatch.setattr(fields, "_real_field_grid", real_grid)
    monkeypatch.setattr(db_persist, "list_asset_dates", asset_dates)
    app = FastAPI()
    app.include_router(fields.router)
    with TestClient(app) as client:
        response = client.get("/v1/fields/field-1/timeseries", params={"index": raw_index})

    assert response.status_code == 200
    body = response.json()
    assert body["index"] == display_label
    assert body["available"] is True
    assert body["real_data"] is True
    assert [(point["datetime"], point["mean"]) for point in body["points"]] == [("2026-10-25", 0.5)]
    assert body["window"]["archived_dates"] == 1
    assert body["window"]["dates_selected"] == 1
    assert body["window"]["truncated"] is False


@pytest.mark.parametrize("index", ["ndvi", "ndmi"])
def test_a_day_this_worker_holds_does_not_hide_the_stored_ones(index):
    """Another worker may have published a later image since."""
    import field_series

    held = {"index": index, "acquisition_date": "2026-09-05", "tenant_id": "t", "cog_url": "x"}
    asked = []

    async def stored(field_id, index, limit=800, **window):
        asked.append((window["since"], window["before"]))
        return [] if window["since"] else ["2026-10-05"]

    async def days(**window):
        return await field_series.archived_days(
            "f", index, "t", [held], stored, required=False, **window
        )

    assert asyncio.run(days()) == {"2026-09-05", "2026-10-05"}
    # A window the store has nothing in: it is asked whether there are images on other days.
    asked.clear()
    assert "2026-10-05" in asyncio.run(days(since="2027-01-01", before="2027-02-01"))
    assert asked == [("2027-01-01", "2027-02-01"), ("", "")]


def test_an_answer_without_points_still_names_the_older_slice():
    window = {"archived_dates": 30, "next_before": "2026-09-25"}
    assert policy.no_series("f1", "NDVI", ["2026-10-25"], window)["window"] == window
    assert "window" not in policy.no_series("f1", "NDVI", ["2026-10-25"], None)


@pytest.mark.parametrize(("configured", "cap"), [("366", 366), ("799", 799), ("5000", 799)])
def test_the_cap_stays_below_what_the_archive_list_returns(configured, cap):
    """At 800 or more, the list ended where the page did, and older days were never announced."""
    import inspect
    import subprocess
    import sys
    from pathlib import Path

    import db_persist

    listed = inspect.signature(db_persist.list_asset_dates).parameters["limit"].default
    out = subprocess.run(
        [sys.executable, "-c", "import raster_http_policy as p; print(p.TIMESERIES_MAX_DATES)"],
        cwd=Path(__file__).parent,
        env={
            **os.environ,
            "RASTER_TIMESERIES_MAX_DATES": configured,
            "PYTHONPATH": os.pathsep.join(filter(None, sys.path)),  # ``shared`` is beside services/
        },
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    assert int(out.stdout.split()[-1]) == cap < listed
