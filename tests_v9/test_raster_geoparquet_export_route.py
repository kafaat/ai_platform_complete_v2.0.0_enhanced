"""The GeoParquet export route maps a failed export read to 503 and forwards the request flags.

`test_raster_geoparquet_export_live_pg.py` proves `db_persist.fetch_field_analytics_for_export`
on real PostgreSQL, but no test called the route (`routers/fields.py`). Catching the wrong
exception there, or dropping `include_raster_assets` on the way down, kept every test green
(hospital delta review of #1771). This calls the route function with the reader replaced by a
plain recorder, so both weakenings turn a test red. The reader's SQL is not exercised here.
"""

from __future__ import annotations

import asyncio
import json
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
    assert result["rows"] == 1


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


def _geoparquet_dependencies():
    # These are declared test dependencies, not optional on a CI test runner.
    # A missing writer/reader must not turn a certification into a skip.
    import geopandas
    import pyarrow.parquet
    import shapely

    return geopandas, pyarrow.parquet, shapely


@pytest.mark.parametrize("include_assets", [False, True])
@pytest.mark.parametrize("missing_geometry", [False, True, "legacy-empty-object"])
def test_route_serializes_every_row(route, monkeypatch, include_assets, missing_geometry):
    gpd, pq, shapely = _geoparquet_dependencies()
    fields, db_persist = route
    polygons = [
        {"type": "Polygon", "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15]]]},
        {"type": "Polygon", "coordinates": [[[45, 16], [45.02, 16], [45.02, 16.02], [45, 16]]]},
    ]
    rows = [
        {"field_id": f"fld-{i}", "tenant_id": _TENANT, "geometry": polygon}
        for i, polygon in enumerate(polygons)
    ]
    if missing_geometry:
        rows[1]["geometry"] = {} if missing_geometry == "legacy-empty-object" else None
    if include_assets:
        rows[0]["cog_uri"] = "s3://probe/own.tif"
        rows[1]["cog_uri"] = None

    async def reader(**kwargs):
        return rows

    monkeypatch.setattr(db_persist, "fetch_field_analytics_for_export", reader)
    request = _request(fields, field_ids=["fld-0", "fld-1"], include_raster_assets=include_assets)
    result = asyncio.run(fields.export_field_analytics_geoparquet(request, x_agent_token="t"))
    assert result["format"] == "GeoParquet"
    assert result["rows"] == 2
    assert result["crs"] == "EPSG:4326"
    path = Path(result["path"])
    assert path.suffix == ".parquet"
    table = pq.read_table(path)
    geo = json.loads(table.schema.metadata[b"geo"])
    assert geo["primary_column"] == "geometry"
    assert geo["columns"]["geometry"]["encoding"] == "WKB"
    assert table.num_rows == 2
    frame = gpd.read_parquet(path).set_index("field_id")
    assert frame.crs.to_epsg() == 4326
    assert set(frame.index) == {"fld-0", "fld-1"}
    assert set(frame.tenant_id) == {_TENANT}
    assert frame.geometry["fld-0"].equals(shapely.geometry.shape(polygons[0]))
    if missing_geometry:
        assert frame.geometry["fld-1"] is None
    else:
        assert frame.geometry["fld-1"].equals(shapely.geometry.shape(polygons[1]))
    assert ("cog_uri" in frame.columns) is include_assets
    if include_assets:
        assert frame.loc["fld-0", "cog_uri"] == "s3://probe/own.tif"


def test_route_reports_actual_writer_failure_as_ndjson(route, monkeypatch):
    gpd, _, _ = _geoparquet_dependencies()
    fields, db_persist = route
    rows = [{"field_id": "fld-a", "tenant_id": _TENANT, "geometry": None}]

    async def reader(**kwargs):
        return rows

    def failed_writer(*args, **kwargs):
        raise OSError("simulated serialization failure")

    monkeypatch.setattr(db_persist, "fetch_field_analytics_for_export", reader)
    monkeypatch.setattr(gpd.GeoDataFrame, "to_parquet", failed_writer)
    result = asyncio.run(
        fields.export_field_analytics_geoparquet(_request(fields), x_agent_token="t")
    )
    assert result["format"] == "NDJSON"
    assert result["geo_parquet_ready"] is False
    assert result["rows"] == 1
    assert result["reason"] == "OSError"
    assert [
        json.loads(line) for line in Path(result["path"]).read_text(encoding="utf-8").splitlines()
    ] == rows


def test_route_serializes_all_null_geometry_as_null(route, monkeypatch):
    gpd, _, _ = _geoparquet_dependencies()
    fields, db_persist = route
    rows = [{"field_id": "fld-a", "tenant_id": _TENANT, "geometry": None}]

    async def reader(**kwargs):
        return rows

    monkeypatch.setattr(db_persist, "fetch_field_analytics_for_export", reader)
    result = asyncio.run(
        fields.export_field_analytics_geoparquet(_request(fields), x_agent_token="t")
    )
    assert result["format"] == "GeoParquet"
    assert result["rows"] == 1
    frame = gpd.read_parquet(result["path"])
    assert frame.crs.to_epsg() == 4326
    assert frame.field_id.tolist() == ["fld-a"]
    assert frame.geometry.isna().all()
