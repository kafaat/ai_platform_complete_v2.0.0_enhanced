"""PERF-02 — the vegetation service asks raster for the window and the count it uses.

It used to request the whole archive and keep 45 days (or one point) of the answer.
The HTTP client is replaced by a recorder at the transport seam; the raster side of the
contract is covered in ``services/raster-service/test_timeseries_recent_window_bounds.py``.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
import vegetation_runtime as runtime

pytestmark = pytest.mark.unit


class _Response:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _recorder(monkeypatch, body):
    calls: list[dict] = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, headers=None):
            calls.append(dict(params or {}))
            return _Response(body)

    monkeypatch.setattr(runtime.httpx, "AsyncClient", Client)
    return calls


def _point(day):
    return {
        "datetime": day,
        "mean": 0.61,
        "scene_id": "S2_" + day,
        "quality_gate_passed": True,
        "valid_pixel_ratio": 1.0,
    }


def test_current_ndvi_asks_for_one_point_inside_the_window(monkeypatch):
    today = date.today()
    calls = _recorder(
        monkeypatch,
        {
            "field_id": "f1",
            "index": "ndvi",
            "available": True,
            "real_data": True,
            "points": [_point(today.isoformat())],
        },
    )
    observed, code = asyncio.run(runtime._current_ndvi_from_raster("f1", tenant_id="t1"))
    assert calls == [
        {
            "index": "ndvi",
            "validated_ndvi": "true",
            "since": (today - timedelta(days=45)).isoformat(),
            "latest": 1,
        }
    ]
    assert code == "OK" and observed["value"] == 0.61


def test_a_series_read_sends_the_window_but_no_count(monkeypatch):
    calls = _recorder(
        monkeypatch,
        {"field_id": "f1", "index": "ndvi", "available": True, "real_data": True, "points": []},
    )
    asyncio.run(runtime._real_timeseries_from_raster("f1", "ndvi", 90, tenant_id="t1"))
    assert calls == [
        {
            "index": "ndvi",
            "validated_ndvi": "true",
            "since": (date.today() - timedelta(days=90)).isoformat(),
        }
    ]


def test_old_imagery_only_keeps_its_diagnostic_code(monkeypatch):
    # Before: raster answered available with old points, the local filter emptied them, and
    # the caller got NO_VALIDATED_NDVI_ASSET. The window now reaches raster, which answers
    # unavailable; without the flag this would have become NO_PROCESSED_IMAGERY.
    _recorder(
        monkeypatch,
        {"available": False, "real_data": False, "points": [], "imagery_outside_window": True},
    )
    assert asyncio.run(runtime._current_ndvi_from_raster("f1", tenant_id="t1")) == (
        None,
        "NO_VALIDATED_NDVI_ASSET",
    )


def test_a_field_with_no_imagery_at_all_is_still_reported_as_unprocessed(monkeypatch):
    _recorder(
        monkeypatch,
        {"available": False, "real_data": False, "points": [], "imagery_outside_window": False},
    )
    assert asyncio.run(runtime._current_ndvi_from_raster("f1", tenant_id="t1")) == (
        None,
        "NO_PROCESSED_IMAGERY",
    )
