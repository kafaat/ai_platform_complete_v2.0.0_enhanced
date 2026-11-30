"""PERF-02 — a recent-window or current-value read does not read the field's whole archive.

``/v1/fields/{id}/timeseries`` with no ``dates`` read every stored scene, and the vegetation
service then kept 45 days of the answer (or one point). The route now accepts ``since`` and
``latest`` and caps discovered dates; these are the two helpers that decide what is read.
"""

from __future__ import annotations

import asyncio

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
    assert policy.no_series("f1", "NDVI", [], archived=30)["imagery_outside_window"] is True
    assert policy.no_series("f1", "NDVI", [], archived=0)["imagery_outside_window"] is False
    assert policy.no_series("f1", "NDVI", ["2026-10-25"], 30)["imagery_outside_window"] is False
