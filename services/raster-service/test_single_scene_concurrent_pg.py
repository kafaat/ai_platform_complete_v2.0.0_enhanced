"""P1-2 (real Postgres): concurrent single-scene enqueues must not leave an orphan run.

Two/eight concurrent enqueue_single_scene_process calls for the SAME product identity converge on
exactly ONE run_item and leave ZERO `planned` single_scene runs without items (the loser of the
ON CONFLICT race must delete the run it just created before returning the winner's item).

CI runs this against the migrated database as the restricted application role.
Local runs without RASTER_TEST_DATABASE_URL skip the integration test.
Run locally with: RASTER_TEST_DATABASE_URL=postgresql://... pytest test_single_scene_concurrent_pg.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

DB_URL = os.getenv("RASTER_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DB_URL, reason="RASTER_TEST_DATABASE_URL is not configured")

FIELD = "fld-p12-concurrent"
DATE = "2026-05-01"
SCENE = "S2_P12_CONCURRENT_0001"
INDEX = "ndvi"


async def _connect():
    import asyncpg

    return await asyncpg.connect(DB_URL, statement_cache_size=0, timeout=5, command_timeout=10)


async def _cleanup(tenant_id: str) -> None:
    conn = await _connect()
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant_id)
        await conn.execute(
            "DELETE FROM backfill_run_items WHERE tenant_id=$1::uuid AND field_id=$2",
            tenant_id,
            FIELD,
        )
        await conn.execute(
            "DELETE FROM backfill_runs WHERE tenant_id=$1::uuid AND field_id=$2", tenant_id, FIELD
        )
    finally:
        await conn.close()


@pytest.mark.parametrize("workers", [2, 8])
def test_concurrent_enqueue_leaves_one_item_and_no_orphan_run(monkeypatch, workers) -> None:
    import asyncpg
    import db_persist

    monkeypatch.setattr(db_persist, "DATABASE_URL", DB_URL)
    tenant_id = str(uuid.uuid4())

    async def _run():
        preflight_barrier = asyncio.Barrier(workers)
        preflight_connections = set()
        created_runs = []
        item_attempts = []
        deletions = []

        class ObservedConnection:
            """Observe real SQL results; synchronize only the empty-item preflight."""

            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            async def fetchrow(self, query, *args, **kwargs):
                row = await self._conn.fetchrow(query, *args, **kwargs)
                if " ".join(query.split()).startswith(
                    "SELECT id, run_id, status, error FROM backfill_run_items "
                ):
                    assert row is None, "every worker must observe the initially absent item"
                    preflight_connections.add(self._conn.get_server_pid())
                    # No worker may insert a run/item before every worker's SELECT
                    # has returned None. The late-reader reuse branch cannot satisfy
                    # this test: every loser must reach ON CONFLICT DO NOTHING.
                    await asyncio.wait_for(preflight_barrier.wait(), timeout=10)
                return row

            async def fetchval(self, query, *args, **kwargs):
                value = await self._conn.fetchval(query, *args, **kwargs)
                statement = " ".join(query.split())
                if statement.startswith("INSERT INTO backfill_runs (") and value is not None:
                    created_runs.append(int(value))
                elif statement.startswith("INSERT INTO backfill_run_items ("):
                    item_attempts.append((int(args[0]), value))
                return value

            async def execute(self, query, *args, **kwargs):
                result = await self._conn.execute(query, *args, **kwargs)
                if " ".join(query.split()).startswith(
                    "DELETE FROM backfill_runs WHERE id=$1 AND run_kind='single_scene' "
                ):
                    deletions.append((int(args[0]), result))
                return result

        async def observed_connect():
            conn = await asyncpg.connect(
                DB_URL, statement_cache_size=0, timeout=5, command_timeout=20
            )
            return ObservedConnection(conn)

        monkeypatch.setattr(db_persist, "_connect", observed_connect)
        common = dict(
            tenant_id=tenant_id,
            field_id=FIELD,
            acquisition_date=DATE,
            index_name=INDEX,
            scene_id=SCENE,
            geometry_revision=1,
            clip_polygon_geojson=None,
        )
        results = await asyncio.wait_for(
            asyncio.gather(
                *[db_persist.enqueue_single_scene_process(**common) for _ in range(workers)],
                return_exceptions=True,
            ),
            timeout=30,
        )
        assert all(isinstance(result, dict) for result in results), results
        assert len(preflight_connections) == workers, preflight_connections
        assert len(created_runs) == len(set(created_runs)) == workers, created_runs
        assert len(item_attempts) == workers, item_attempts
        assert {run_id for run_id, _ in item_attempts} == set(created_runs), item_attempts
        winner_runs = {run_id for run_id, item_id in item_attempts if item_id is not None}
        loser_runs = {run_id for run_id, item_id in item_attempts if item_id is None}
        assert len(winner_runs) == 1, item_attempts
        assert len(loser_runs) == workers - 1, item_attempts
        assert len(deletions) == workers - 1, deletions
        assert {run_id for run_id, _ in deletions} == loser_runs, deletions
        assert all(result == "DELETE 1" for _, result in deletions), deletions

        conn = await _connect()
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant_id)
            items = await conn.fetchval(
                "SELECT count(*) FROM backfill_run_items WHERE tenant_id=$1::uuid "
                "AND field_id=$2 AND scene_id=$3",
                tenant_id,
                FIELD,
                SCENE,
            )
            orphan_runs = await conn.fetchval(
                "SELECT count(*) FROM backfill_runs r WHERE r.tenant_id=$1::uuid AND r.field_id=$2 "
                "AND r.run_kind='single_scene' "
                "AND NOT EXISTS (SELECT 1 FROM backfill_run_items i WHERE i.run_id=r.id)",
                tenant_id,
                FIELD,
            )
            surviving_runs = await conn.fetch(
                "SELECT id FROM backfill_runs WHERE tenant_id=$1::uuid AND field_id=$2 "
                "AND run_kind='single_scene'",
                tenant_id,
                FIELD,
            )
        finally:
            await conn.close()
        assert {row["id"] for row in surviving_runs} == winner_runs, surviving_runs
        assert {result["run_id"] for result in results} == winner_runs, results
        assert sum(result["status"] == "planned" for result in results) == 1, results
        assert sum(result["status"] == "in_progress" for result in results) == workers - 1, results
        return results, items, orphan_runs

    try:
        results, items, orphan_runs = asyncio.run(_run())
        assert all(r is not None for r in results), results
        assert items == 1, f"expected exactly one canonical run_item, got {items}"
        assert orphan_runs == 0, f"expected zero orphan single_scene runs, got {orphan_runs}"
        # All callers converge on the same item id.
        assert all(r.get("item_id") is not None for r in results), results
        assert len({r["item_id"] for r in results}) == 1, results
    finally:

        async def cleanup_with_timeout():
            await asyncio.wait_for(_cleanup(tenant_id), timeout=10)

        asyncio.run(cleanup_with_timeout())


def test_an_image_from_before_its_share_was_recorded_is_processed_again(
    monkeypatch, tmp_path
) -> None:
    """Such an image is never approved. A request to process it must therefore not be answered
    "ready", and the image processed again must read back with the share measured on its field."""
    import backfill_scan_worker
    import db_persist
    import numpy as np
    import raster_quality
    import rasterio
    from imagery_product_identity import canonical_processing_version
    from raster_api_models import ProcessRequest
    from raster_asset_persistence import persist_raster_asset
    from rasterio.transform import from_origin

    monkeypatch.setattr(db_persist, "DATABASE_URL", DB_URL)
    monkeypatch.setattr(raster_quality, "ALGORITHM_VERSION", canonical_processing_version())
    monkeypatch.setenv("RASTER_READ_POOL_SIZE", "0")
    tenant, field = str(uuid.uuid4()), f"fld_share_{uuid.uuid4().hex[:8]}"
    boundary = {
        "type": "Polygon",
        "coordinates": [[[44, 15.96], [44.04, 15.96], [44.04, 16], [44, 16], [44, 15.96]]],
    }
    path = tmp_path / "ndvi.tif"
    values = np.full((4, 4), 0.5, dtype="float32")
    values[0] = np.nan  # a quarter of the field
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=4,
        height=4,
        count=1,
        crs="EPSG:4326",
        dtype="float32",
        nodata=np.nan,
        transform=from_origin(44, 16, 0.01, 0.01),
    ) as dst:
        dst.write(values, 1)

    async def sql(query, *args, method="execute"):
        conn = await _connect()
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
            return await getattr(conn, method)(query, *args)
        finally:
            await conn.close()

    def process():
        req = ProcessRequest(
            field_id=field,
            tenant_id=tenant,
            scene_id=SCENE,
            capture_datetime=DATE,
            indicator=INDEX,
            source_format="sentinel2_l2a",
            bands={"red": 1, "nir": 2},
            provider="element84",
            raster_url="file:///scene.tif",
            precomputed_index=True,
            geometry_revision=1,
        )
        stats = {"valid_pixels": 12, "nodata_pixels": 4, "mean": 0.5, "min": 0.5, "max": 0.5}
        assert persist_raster_asset(
            req,
            path.as_uri(),
            {"spatial_sampling": {"output_pixel_size_m": 1000}},
            [44, 15.96, 44.04, 16],
            stats | {"cog": {"path": str(path)}, "cloud_pct": 0.0},
            job_id="job_share",
        )

    def request(index=INDEX):
        return asyncio.run(
            db_persist.enqueue_single_scene_process(
                tenant_id=tenant,
                field_id=field,
                acquisition_date=DATE,
                index_name=index,
                scene_id=SCENE,
                geometry_revision=1,
                clip_polygon_geojson=None,
                provider="element84",
            )
        )

    def ready(asked, index=INDEX, thermal_key=None):
        async def ask():
            conn = await _connect()
            try:
                await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
                return await backfill_scan_worker._ready_asset(
                    conn,
                    tenant=tenant,
                    field=field,
                    index=index,
                    scene={"item_id": SCENE},
                    scene_id=SCENE,
                    acq=DATE,
                    geom_rev=1,
                    proc_ver=canonical_processing_version(),
                    native=None,
                    thermal_key=thermal_key,
                    asked=asked,
                )
            finally:
                await conn.close()

        return asyncio.run(ask()) == 1

    def store_share(expression):
        asyncio.run(
            sql(f"UPDATE raster_assets SET provenance={expression} WHERE field_id=$1", field)
        )

    try:
        asyncio.run(
            sql(
                "INSERT INTO fields(field_id,tenant_id,name,geometry) VALUES($1,$2::uuid,'x',$3)",
                field,
                tenant,
                json.dumps(boundary),
            )
        )
        asyncio.run(
            sql(
                "INSERT INTO field_geometry_history(field_id,tenant_id,revision,geometry) "
                "VALUES($1,$2::uuid,1,$3::jsonb)",
                field,
                tenant,
                json.dumps(boundary),
            )
        )
        first = request()
        assert first["status"] == "planned", first
        process()
        asyncio.run(
            sql("UPDATE backfill_run_items SET status='persisted' WHERE field_id=$1", field)
        )
        stored = asyncio.run(db_persist.fetch_latest_asset(field, INDEX, DATE, tenant))
        assert stored["field_coverage"]["valid_pixel_ratio"] == 0.75, stored
        assert request()["status"] == "already_ready"
        assert ready(asked=True) and ready(asked=False)

        store_share("provenance || '{\"field_coverage\": null}'")
        assert ready(asked=False), "a scan does not come back to what cannot be measured"
        assert not ready(asked=True), "a person's request does"

        store_share("provenance - 'field_coverage'")
        assert not ready(asked=True) and not ready(asked=False)
        again = request()
        assert again["status"] == "planned" and again["item_id"] == first["item_id"], again
        process()
        assert request()["status"] == "already_ready", "its share is recorded now"
        assert ready(asked=True) and ready(asked=False)
        assert (
            asyncio.run(
                sql(
                    "SELECT count(*) FROM raster_assets WHERE field_id=$1", field, method="fetchval"
                )
            )
            == 1
        ), "the same row, processed again"

        # A land surface temperature is found by its product key, and follows the same rule.
        asyncio.run(
            sql("UPDATE raster_assets SET product_identity_key='heat' WHERE field_id=$1", field)
        )
        assert ready(asked=False, index="lst", thermal_key="heat")
        store_share("provenance - 'field_coverage'")
        assert not ready(asked=False, index="lst", thermal_key="heat")

        # A picture decides nothing: without a share it is ready all the same.
        asyncio.run(sql("UPDATE raster_assets SET index_name='truecolor' WHERE field_id=$1", field))
        assert request("truecolor")["status"] == "already_ready"
        assert ready(asked=True, index="truecolor") and ready(asked=False, index="truecolor")
    finally:
        for table in ("raster_assets", "backfill_run_items", "backfill_runs"):
            asyncio.run(sql(f"DELETE FROM {table} WHERE field_id=$1", field))
