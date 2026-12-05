"""A candidate in another field or tenant must not hide a historical repair."""

import json
import os
from uuid import uuid4

import asyncpg
import pytest
from ndvi_revision_inventory import inventory

DB_URL = os.getenv("RASTER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="RASTER_TEST_DATABASE_URL is not configured")


@pytest.mark.asyncio
async def test_inventory_paginates_without_borrowing_another_fields_candidate():
    from ndvi_revision import LEGACY_NATIVE, SIGNED_NATIVE

    tenants = [uuid4(), uuid4()]
    field_a = "audit_" + uuid4().hex
    field_b = "audit_" + uuid4().hex
    conn = await asyncpg.connect(DB_URL)

    async def put(t, field, algorithm, day, revision=1, status="ready"):
        await conn.execute("SELECT set_config('app.current_tenant',$1,false)", str(t))
        return await conn.fetchval(
            """INSERT INTO raster_assets(tenant_id,field_id,index_name,scene_id,acquisition_date,
            geometry_revision,field_geometry_hash,qa_mask_version,algorithm_version,asset_status,provenance)
            VALUES($1,$2,'ndvi','cdse:sh:77',$3::text::date,$4,'geom','mask',$5,$6,'{"provider":"cdse"}') RETURNING id""",
            t,
            field,
            day,
            revision,
            algorithm,
            status,
        )

    try:
        await put(tenants[0], field_a, LEGACY_NATIVE, "2025-03-01")
        await put(tenants[0], field_b, SIGNED_NATIVE, "2025-03-01")
        await put(tenants[1], field_a, SIGNED_NATIVE, "2025-03-01")
        await put(tenants[0], field_a, SIGNED_NATIVE, "2025-03-02")
        await put(tenants[0], field_a, "future-version", "2025-03-03")
        first = await inventory(conn, tenants[0], field=field_a, limit=1)
        assert [x["action"] for x in first["rows"]] == ["legacy_ready_review_for_reprocessing"]
        rest = await inventory(conn, tenants[0], field=field_a, after_id=first["next_after_id"])
        assert [x["action"] for x in rest["rows"]] == [
            "signed_not_eligible_review",
            "unknown_version_review",
        ]
        assert rest["next_after_id"] is None
        await put(tenants[0], field_a, SIGNED_NATIVE, "2025-03-01", status="failed")
        after = await inventory(conn, tenants[0], field=field_a, limit=1)
        assert after["rows"][0]["action"] == "signed_candidate_check_serving_receipt"
        assert after["rows"][0]["asset_status"] == "ready"  # inspection leaves the old row alone
        # Add a correctly bound signed result. An unknown algorithm, poor successor or
        # row from a neighbouring field above never constituted this evidence.
        await conn.execute("SELECT set_config('app.current_tenant',$1,false)", str(tenants[0]))
        mask = "cdse-native-scl-datamask/2"
        await conn.execute(
            "UPDATE raster_assets SET qa_mask_version=$2 WHERE tenant_id=$1", tenants[0], mask
        )
        signed = {
            "scene_id": "cdse:sh:77",
            "algorithm_version": SIGNED_NATIVE,
            "qa_mask_version": mask,
            "acquisition_datetime": "2025-03-01T10:00:00+00:00",
            "input_checksum": "a" * 64,
            "request_sha256": "b" * 64,
            "native_valid_pixels": 24,
        }
        provenance = {
            "provider": "cdse",
            "current_cog_uri": "file:///verified-test.tif",
            "stats": {"cdse_native_qa": signed, "cloud_mask_applied": True},
        }
        await conn.execute(
            """UPDATE raster_assets SET asset_status='ready',valid_pixel_ratio=.8,
             cog_uri='file:///verified-test.tif',provenance=$3::jsonb
             WHERE tenant_id=$1 AND field_id=$2 AND algorithm_version=$4 AND acquisition_date='2025-03-01'""",
            tenants[0],
            field_a,
            json.dumps(provenance),
            SIGNED_NATIVE,
        )
        verified = await inventory(conn, tenants[0], field=field_a)
        assert [x["action"] for x in verified["rows"]] == [
            "superseded_by_validated_signed",
            "signed_not_eligible_review",
            "unknown_version_review",
            "signed_receipt_eligible",
        ]
    finally:
        for t in tenants:
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", str(t))
            await conn.execute("DELETE FROM raster_assets WHERE tenant_id=$1", t)
        await conn.close()
