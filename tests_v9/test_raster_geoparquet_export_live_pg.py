"""The raster-service GeoParquet export reads real fields from the migrated schema.

`db_persist.fetch_field_analytics_for_export` selected `f.id` (the key is `field_id`) and
`COALESCE(f.geom, f.geometry)` (PostGIS geometry against GeoJSON jsonb). PostgreSQL rejected the
query, the broad `except` returned `[]`, and `POST /v1/fields/analytics/geoparquet/export`
reported success with zero rows (lab audit, PREPARE against the full MANIFEST schema).

This seeds one field with a PostGIS `geom` and one with only GeoJSON `geometry`, runs the real
function against the migrated database, and expects both rows with a GeoJSON mapping each.
`trg_fields_sync_geom` fills `geom` on insert, so the GeoJSON-only row has `geom` cleared
afterwards (the trigger fires only on `UPDATE OF geometry`) and its geometry is distinct, so
only the `f.geometry` fallback can return it. A raster asset of another tenant on the same
`field_id` must not join (hospital review of #1771).

Run: ``TEST_DATABASE_URL=… pytest -m integration <this file>``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

_DSN = os.environ.get("TEST_DATABASE_URL")
_ROOT = Path(__file__).resolve().parents[1]

# On a certifying runner (ci.yml's shared integration step, scripts/lab/run.sh) a missing
# driver or database is a failure, not a green skip.
CERTIFICATION_REQUIRED = os.getenv("RASTER_GEOPARQUET_EXPORT_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:  # pragma: no cover - integration environments install it
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")

if CERTIFICATION_REQUIRED and not _DSN:
    raise RuntimeError("RASTER_GEOPARQUET_EXPORT_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL")
_SKIP_WITHOUT_DB = pytest.mark.skipif(
    not _DSN and not CERTIFICATION_REQUIRED, reason="TEST_DATABASE_URL is not set"
)

_POLYGON = {
    "type": "Polygon",
    "coordinates": [[[44.0, 15.0], [44.01, 15.0], [44.01, 15.01], [44.0, 15.01], [44.0, 15.0]]],
}
_JSON_ONLY_POLYGON = {
    "type": "Polygon",
    "coordinates": [[[45.0, 16.0], [45.02, 16.0], [45.02, 16.02], [45.0, 16.02], [45.0, 16.0]]],
}


def _db_persist(monkeypatch):
    raster = str(_ROOT / "services" / "raster-service")
    if raster not in sys.path:
        sys.path.insert(0, raster)
    import db_persist

    monkeypatch.setattr(db_persist, "DATABASE_URL", _DSN)
    return db_persist


@_SKIP_WITHOUT_DB
def test_export_returns_seeded_fields_with_geojson(monkeypatch):
    db_persist = _db_persist(monkeypatch)
    tenant = str(uuid.uuid4())
    other_tenant = str(uuid.uuid4())
    with_geom = f"fld_geo_{uuid.uuid4().hex[:10]}"
    json_only = f"fld_geo_{uuid.uuid4().hex[:10]}"

    async def scenario():
        admin = await asyncpg.connect(_DSN)
        try:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry) VALUES "
                "($1, 'export probe a', $3::uuid, $4::jsonb),"
                "($2, 'export probe b', $3::uuid, $5::jsonb)",
                with_geom,
                json_only,
                tenant,
                json.dumps(_POLYGON),
                json.dumps(_JSON_ONLY_POLYGON),
            )
            # The insert trigger derived geom for both; clear it on one so only the GeoJSON
            # fallback can supply that row's geometry.
            await admin.execute("UPDATE fields SET geom = NULL WHERE field_id = $1", json_only)
            assert await admin.fetchval(
                "SELECT geom IS NULL FROM fields WHERE field_id = $1", json_only
            )
            await admin.execute(
                "INSERT INTO raster_assets (field_id, tenant_id, index_name, cog_uri) VALUES "
                "($1, $2::uuid, 'ndvi', 's3://probe/own.tif'),"
                "($1, $3::uuid, 'ndvi', 's3://probe/other-tenant.tif')",
                with_geom,
                tenant,
                other_tenant,
            )
            rows = await db_persist.fetch_field_analytics_for_export(tenant_id=tenant)
            only = await db_persist.fetch_field_analytics_for_export(
                tenant_id=tenant, field_ids=[json_only]
            )
            other = await db_persist.fetch_field_analytics_for_export(tenant_id=str(uuid.uuid4()))
            bare = await db_persist.fetch_field_analytics_for_export(
                tenant_id=tenant, include_raster_assets=False
            )
            return rows, only, other, bare
        finally:
            await admin.execute(
                "DELETE FROM raster_assets WHERE field_id = ANY($1::varchar[])",
                [with_geom, json_only],
            )
            await admin.execute(
                "DELETE FROM fields WHERE field_id = ANY($1::varchar[])", [with_geom, json_only]
            )
            await admin.close()

    rows, only, other, bare = asyncio.run(scenario())
    assert sorted(r["field_id"] for r in rows) == sorted([with_geom, json_only])
    by_field = {r["field_id"]: r for r in rows}
    for row in rows:
        assert row["tenant_id"] == tenant
        assert isinstance(row["geometry"], dict), row
        assert row["geometry"]["type"] == "Polygon"
    # The GeoJSON-only row's geometry comes from f.geometry (geom is NULL).
    assert by_field[json_only]["geometry"]["coordinates"][0][0] == [45.0, 16.0]
    assert by_field[with_geom]["geometry"]["coordinates"][0][0] == [44.0, 15.0]
    # Only the caller's raster asset joins; the other tenant's asset on the same field does not.
    assert by_field[with_geom]["cog_uri"] == "s3://probe/own.tif"
    assert [r["field_id"] for r in only] == [json_only]
    assert other == []
    # include_raster_assets=false: one geometry row per field, no raster columns.
    assert sorted(r["field_id"] for r in bare) == sorted([with_geom, json_only])
    assert all("cog_uri" not in r and isinstance(r["geometry"], dict) for r in bare)


@_SKIP_WITHOUT_DB
def test_export_query_failure_raises_instead_of_an_empty_success(monkeypatch):
    """A configured database whose query or connection fails must not look like an empty
    export (hospital review of #1771). Real PostgreSQL, no stand-in connection."""
    db_persist = _db_persist(monkeypatch)
    # The server rejects the query ("LIMIT must not be negative"). A non-UUID tenant would be
    # refused by asyncpg's encoder before reaching PostgreSQL (hospital delta review).
    with pytest.raises(db_persist.AnalyticsExportUnavailable) as rejected:
        asyncio.run(
            db_persist.fetch_field_analytics_for_export(tenant_id=str(uuid.uuid4()), limit=-1)
        )
    assert isinstance(rejected.value.__cause__, asyncpg.PostgresError)
    # A configured database that refuses the connection (nothing listens on port 1).
    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://probe:probe@127.0.0.1:1/probe")
    with pytest.raises(db_persist.AnalyticsExportUnavailable):
        asyncio.run(db_persist.fetch_field_analytics_for_export(tenant_id=str(uuid.uuid4())))
    # Without a configured database the export stays an empty, intended no-database mode.
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    assert asyncio.run(db_persist.fetch_field_analytics_for_export(tenant_id=None)) == []


@_SKIP_WITHOUT_DB
def test_export_route_preserves_null_geometry_and_tenant_assets(monkeypatch, tmp_path):
    """Witness the actual route -> PostgreSQL/PostGIS reader -> GeoParquet serializer."""
    import geopandas as gpd
    import pyarrow.parquet as pq
    from fastapi import HTTPException
    from shapely.geometry import shape

    from tests_v9 import service_module

    service_module.purge_generic_modules()
    # monkeypatch puts the module other tests already hold back afterwards: a bare pop makes the
    # next `import db_persist` take whichever service comes first on sys.path.
    monkeypatch.delitem(sys.modules, "db_persist", raising=False)
    raster = _ROOT / "services" / "raster-service"
    monkeypatch.syspath_prepend(str(_ROOT))
    monkeypatch.syspath_prepend(str(raster))
    db_persist = _db_persist(monkeypatch)
    import raster_security_context
    import raster_settings
    import routers.fields as route

    assert Path(route.__file__).resolve().is_relative_to(raster)
    assert Path(db_persist.__file__).resolve().is_relative_to(raster)
    tenant, other_tenant = (str(uuid.uuid4()) for _ in range(2))
    with_geom, missing_geom, foreign_field = (f"fld_geo_{uuid.uuid4().hex[:10]}" for _ in range(3))
    synthetic_token = "isolated-geoparquet-test"
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", synthetic_token)
    monkeypatch.setattr(raster_settings, "UPLOAD_DIR", str(tmp_path))

    async def scenario():
        admin = await asyncpg.connect(_DSN)
        context = raster_security_context.REQ_TENANT.set(tenant)
        try:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry) VALUES "
                "($1, 'export with geometry', $4::uuid, $6::jsonb),"
                "($2, 'export without geometry', $4::uuid, NULL),"
                "($3, 'foreign field', $5::uuid, $6::jsonb)",
                with_geom,
                missing_geom,
                foreign_field,
                tenant,
                other_tenant,
                json.dumps(_POLYGON),
            )
            assert await admin.fetchval(
                "SELECT geometry IS NULL AND geom IS NULL FROM fields WHERE field_id = $1",
                missing_geom,
            )
            await admin.execute(
                "INSERT INTO raster_assets (field_id, tenant_id, index_name, cog_uri) VALUES "
                "($1, $3::uuid, 'ndvi', 's3://probe/own.tif'),"
                "($1, $4::uuid, 'ndvi', 's3://probe/other-tenant.tif'),"
                "($2, $3::uuid, 'ndvi', 's3://probe/null-geometry-own.tif')",
                with_geom,
                missing_geom,
                tenant,
                other_tenant,
            )
            for include in (True, False):
                request = route.GeoParquetExportRequest(
                    tenant_id=tenant,
                    field_ids=[with_geom, missing_geom, foreign_field],
                    include_raster_assets=include,
                    output_name=f"live_geom_{include}",
                )
                result = await route.export_field_analytics_geoparquet(
                    request, x_agent_token=synthetic_token
                )
                assert result["format"] == "GeoParquet"
                assert result["rows"] == 2
                assert result["crs"] == "EPSG:4326"
                table = pq.read_table(result["path"])
                assert table.num_rows == 2
                metadata = json.loads(table.schema.metadata[b"geo"])
                assert metadata["columns"]["geometry"]["encoding"] == "WKB"
                frame = gpd.read_parquet(result["path"]).set_index("field_id")
                assert frame.crs.to_epsg() == 4326
                assert set(frame.index) == {with_geom, missing_geom}
                assert set(frame.tenant_id) == {tenant}
                assert frame.loc[with_geom, "geometry"].equals(shape(_POLYGON))
                assert frame.loc[missing_geom, "geometry"] is None
                assert ("cog_uri" in frame.columns) is include
                if include:
                    assert frame.loc[with_geom, "cog_uri"] == "s3://probe/own.tif"
                    assert frame.loc[missing_geom, "cog_uri"] == "s3://probe/null-geometry-own.tif"
            only_null = await route.export_field_analytics_geoparquet(
                route.GeoParquetExportRequest(
                    field_ids=[missing_geom], output_name="live_null_only"
                ),
                x_agent_token=synthetic_token,
            )
            assert only_null["format"] == "GeoParquet"
            assert only_null["rows"] == 1
            assert gpd.read_parquet(only_null["path"]).geometry.isna().all()
            # Exercise the actual tenant guard, not a substituted authentication function.
            with pytest.raises(HTTPException) as denied:
                await route.export_field_analytics_geoparquet(
                    route.GeoParquetExportRequest(tenant_id=other_tenant),
                    x_agent_token=synthetic_token,
                )
            assert denied.value.status_code == 403
        finally:
            raster_security_context.REQ_TENANT.reset(context)
            ids = [with_geom, missing_geom, foreign_field]
            await admin.execute(
                "DELETE FROM raster_assets WHERE field_id = ANY($1::varchar[])", ids
            )
            await admin.execute("DELETE FROM fields WHERE field_id = ANY($1::varchar[])", ids)
            await admin.close()

    try:
        asyncio.run(scenario())
    finally:
        service_module.purge_generic_modules()
        sys.modules.pop("db_persist", None)
