"""The GeoParquet export route maps a failed export read to 503 and forwards the request flags.

`test_raster_geoparquet_export_live_pg.py` proves `db_persist.fetch_field_analytics_for_export`
on real PostgreSQL, but no test called the route (`routers/fields.py`). Catching the wrong
exception there, or dropping `include_raster_assets` on the way down, kept every test green
(hospital delta review of #1771). This calls the route function with the reader replaced by a
plain recorder, so both weakenings turn a test red. The reader's SQL is not exercised here.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_ROOT = Path(__file__).resolve().parents[1]
_RASTER = _ROOT / "services" / "raster-service"

pytest.importorskip("fastapi")

from fastapi import HTTPException  # noqa: E402

from tests_v9 import service_module  # noqa: E402

_TENANT = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def route(monkeypatch, tmp_path):
    # `routers` and `db_persist` exist in several services and sys.modules is keyed by name:
    # another test's `routers` package hides raster-service's `routers.fields` (pattern #570).
    service_module.purge_generic_modules()
    sys.modules.pop("db_persist", None)
    monkeypatch.syspath_prepend(str(_ROOT))
    monkeypatch.syspath_prepend(str(_RASTER))
    import db_persist
    import routers.fields as fields

    assert Path(fields.__file__).resolve().is_relative_to(_RASTER)
    assert Path(db_persist.__file__).resolve().is_relative_to(_RASTER)
    yield_value = (fields, db_persist)
    monkeypatch.setattr(fields, "_require_service_token", lambda token: None)
    monkeypatch.setattr(fields, "_authenticated_tenant", lambda requested: _TENANT)
    monkeypatch.setattr(fields, "_upload_dir", lambda: str(tmp_path))
    yield yield_value
    service_module.purge_generic_modules()
    sys.modules.pop("db_persist", None)


def _request(fields, **overrides):
    body = {"field_ids": ["fld-a"], "output_name": "probe"} | overrides
    return fields.GeoParquetExportRequest(**body)


@pytest.mark.parametrize("include_raster_assets", [True, False])
def test_the_route_forwards_include_raster_assets(route, monkeypatch, include_raster_assets):
    fields, db_persist = route
    calls = []

    async def reader(**kwargs):
        calls.append(kwargs)
        return [{"field_id": "fld-a", "tenant_id": _TENANT, "geometry": None}]

    monkeypatch.setattr(db_persist, "fetch_field_analytics_for_export", reader)
    req = _request(fields, include_raster_assets=include_raster_assets)
    result = asyncio.run(fields.export_field_analytics_geoparquet(req, x_agent_token="t"))

    assert calls == [
        {
            "tenant_id": _TENANT,
            "field_ids": ["fld-a"],
            "include_raster_assets": include_raster_assets,
        }
    ]
    assert result["rows"] in (0, 1)


def test_a_failed_export_read_is_503_not_an_empty_export(route, monkeypatch):
    fields, db_persist = route

    async def reader(**kwargs):
        raise db_persist.AnalyticsExportUnavailable("query failed")

    monkeypatch.setattr(db_persist, "fetch_field_analytics_for_export", reader)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(fields.export_field_analytics_geoparquet(_request(fields), x_agent_token="t"))

    assert exc.value.status_code == 503
    # The detail is generic: nothing from the database error reaches the client.
    assert "query failed" not in str(exc.value.detail)
