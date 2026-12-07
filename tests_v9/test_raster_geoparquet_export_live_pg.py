"""The raster-service GeoParquet export reads real fields from the migrated schema.

`db_persist.fetch_field_analytics_for_export` selected `f.id` (the key is `field_id`) and
`COALESCE(f.geom, f.geometry)` (PostGIS geometry against GeoJSON jsonb). PostgreSQL rejected the
query, the broad `except` returned `[]`, and `POST /v1/fields/analytics/geoparquet/export`
reported success with zero rows (lab audit, PREPARE against the full MANIFEST schema).

This seeds one field with a PostGIS `geom` and one with only GeoJSON `geometry`, runs the real
function against the migrated database, and expects both rows with a GeoJSON mapping each.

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

try:
    import asyncpg
except ImportError:  # pragma: no cover - integration environments install it
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")

_SKIP_WITHOUT_DB = pytest.mark.skipif(not _DSN, reason="TEST_DATABASE_URL is not set")

_POLYGON = {
    "type": "Polygon",
    "coordinates": [[[44.0, 15.0], [44.01, 15.0], [44.01, 15.01], [44.0, 15.01], [44.0, 15.0]]],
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
    with_geom = f"fld_geo_{uuid.uuid4().hex[:10]}"
    json_only = f"fld_geo_{uuid.uuid4().hex[:10]}"

    async def scenario():
        admin = await asyncpg.connect(_DSN)
        try:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry, geom) VALUES "
                "($1, 'export probe a', $3::uuid, $4::jsonb, ST_SetSRID(ST_GeomFromGeoJSON($4), 4326)),"
                "($2, 'export probe b', $3::uuid, $4::jsonb, NULL)",
                with_geom,
                json_only,
                tenant,
                json.dumps(_POLYGON),
            )
            rows = await db_persist.fetch_field_analytics_for_export(tenant_id=tenant)
            only = await db_persist.fetch_field_analytics_for_export(
                tenant_id=tenant, field_ids=[json_only]
            )
            other = await db_persist.fetch_field_analytics_for_export(tenant_id=str(uuid.uuid4()))
            return rows, only, other
        finally:
            await admin.execute(
                "DELETE FROM fields WHERE field_id = ANY($1::varchar[])", [with_geom, json_only]
            )
            await admin.close()

    rows, only, other = asyncio.run(scenario())
    assert sorted(r["field_id"] for r in rows) == sorted([with_geom, json_only])
    for row in rows:
        assert row["tenant_id"] == tenant
        assert isinstance(row["geometry"], dict), row
        assert row["geometry"]["type"] == "Polygon"
    assert [r["field_id"] for r in only] == [json_only]
    assert other == []
