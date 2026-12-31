"""Single disposable restricted PG16/PostGIS + MinIO identity witness.

The canonical bridge remains file-only. One real local READY source row and its
version anchor the same COG bytes and derived Zarr in the existing S3 lab.
No production publication, remote source row, or scheduler is asserted.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tools.eo_acceptance import qualify_raster_zarr as bridge
from tools.eo_acceptance.tests.test_qualify_raster_zarr_s3 import _run_minio_roundtrip


def _disposable_dsn(env):
    # Not merely a DSN from the service environment: exact existing CI fixture
    # role, disposable loopback port/database and independent explicit opt-in.
    dsn = env.get("RASTER_TEST_DATABASE_URL")
    if env.get("GEO_R16_PG_LIVE_REQUIRED") != "1" or dsn not in {
        "postgresql://sahool_app@localhost:5435/sahool",
        "postgresql://sahool_app@127.0.0.1:5435/sahool",
    }:
        raise ValueError("restricted_disposable_pg_fixture_required")
    return dsn


def test_unified_pg_requires_exact_disposable_fixture():
    env = {
        "GEO_R16_PG_LIVE_REQUIRED": "1",
        "RASTER_TEST_DATABASE_URL": "postgresql://sahool_app@localhost:5435/sahool",
        "DATABASE_URL": "postgresql://production.invalid/platform",
    }
    assert _disposable_dsn(env) == env["RASTER_TEST_DATABASE_URL"]
    for replacement in (
        "postgresql://sahool_user@localhost:5435/sahool",
        "postgresql://sahool_app@external.invalid:5435/sahool",
        "postgresql://sahool_app@localhost:5432/sahool",
        "postgresql://sahool_app@localhost:5435/production",
        "postgresql://sahool_app@localhost:5435/sahool?host=external.invalid",
    ):
        with pytest.raises(ValueError):
            _disposable_dsn(dict(env, RASTER_TEST_DATABASE_URL=replacement))
    with pytest.raises(ValueError):
        _disposable_dsn(dict(env, GEO_R16_PG_LIVE_REQUIRED="0"))


@contextmanager
def _restricted_catalogue(source, _values, monkeypatch):
    dsn = _disposable_dsn(os.environ)
    import asyncpg
    import db_persist as db
    import rasterio
    from indicator_product_identity import ProductIdentity
    from rasterio.warp import transform_bounds

    monkeypatch.setattr(db, "DATABASE_URL", dsn)
    monkeypatch.setenv("RASTER_READ_POOL_SIZE", "0")
    tenant, foreign = str(uuid4()), str(uuid4())
    field = "fld_" + uuid4().hex
    scene = "scene-" + uuid4().hex
    algorithm, mask = "synthetic-v1", "synthetic-mask-v1"
    identity = ProductIdentity(
        tenant, field, scene, "ndmi", algorithm, mask, field_id=field
    )
    product_key = identity.key()
    with rasterio.open(source) as src:
        lonlat = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    checked = {"count": 0, "stale_rejected": False, "requalification_bound": False}

    async def open_scoped():
        conn = await asyncpg.connect(dsn, statement_cache_size=0)
        try:
            await conn.execute(
                "SELECT set_config('app.current_tenant',$1,false)", tenant
            )
            return conn
        except BaseException:
            await conn.close()
            raise

    async def setup():
        conn = await open_scoped()
        try:
            role = await conn.fetchrow(
                """SELECT current_user = 'sahool_app' AS expected_role,
                       NOT (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole) AS restricted,
                       current_setting('server_version_num')::integer / 10000 AS pg_major,
                       PostGIS_version() AS postgis,
                       row_security_active('fields') AS field_rls,
                       row_security_active('raster_assets') AS asset_rls
                   FROM pg_roles WHERE rolname=current_user"""
            )
            assert (
                role["expected_role"] and role["restricted"] and role["pg_major"] == 16
            )
            assert role["postgis"] and role["field_rls"] and role["asset_rls"]
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                    field,
                    tenant,
                )
                row = await conn.fetchrow(
                    """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                      index_name,cog_uri,algorithm_version,asset_status,product_identity_key,
                      quality_score,valid_pixel_ratio,coverage_ratio,geometry_revision,
                      field_geometry_hash,qa_mask_version,footprint)
                    VALUES ($1::text,$2::uuid,$3,DATE '2026-01-01','ndmi',$4,$5,'ready',$6,
                      95,1,1,1,$1,$7,ST_MakeEnvelope($8,$9,$10,$11,4326))
                    RETURNING id,xmin::text AS row_version""",
                    field,
                    tenant,
                    scene,
                    source.as_uri(),
                    algorithm,
                    product_key,
                    mask,
                    *lonlat,
                )
                # Independent proof that the other tenant cannot read even this exact ID.
                await conn.execute(
                    "SELECT set_config('app.current_tenant',$1,false)", foreign
                )
                assert not await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM raster_assets WHERE id=$1)", row["id"]
                )
                assert not await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM fields WHERE field_id=$1)", field
                )
            return dict(row), dict(role)
        finally:
            await conn.close()

    inserted, role = asyncio.run(setup())
    expected_identity = {
        "tenant_id": tenant,
        "field_id": field,
        "indicator": "ndmi",
        "acquisition_date": "2026-01-01",
        "asset_id": inserted["id"],
        "row_version": inserted["row_version"],
        "scene_id": scene,
        "geometry_revision": 1,
        "field_geometry_hash": field,
        "algorithm_version": algorithm,
        "qa_mask_version": mask,
    }

    async def current_row():
        assert await db.field_owner_tenant(field) == tenant
        layer = await db.fetch_latest_asset(
            field, "ndmi", date="2026-01-01", tenant_id=tenant, required=True
        )
        assert layer is not None and layer["asset_status"] == "ready"
        return dict(layer, tenant_id=tenant, field_id=field, index="ndmi")

    async def verify(derived_identity):
        assert derived_identity == expected_identity
        layer = await current_row()
        assert layer["_catalogue_version"] == (inserted["id"], inserted["row_version"])
        assert layer["cog_url"] == source.as_uri()
        await db.confirm_asset_versions([(layer, "2026-01-01")])
        conn = await open_scoped()
        try:
            row = await conn.fetchrow(
                """SELECT product_identity_key, xmin::text AS row_version,
                          ST_SRID(footprint) AS srid, ST_IsValid(footprint) AS valid
                   FROM raster_assets WHERE id=$1 AND field_id=$2 AND tenant_id=$3::uuid
                     AND asset_status='ready'""",
                inserted["id"],
                field,
                tenant,
            )
            assert row["product_identity_key"] == product_key
            assert row["row_version"] == inserted["row_version"]
            assert row["srid"] == 4326 and row["valid"]
        finally:
            await conn.close()
        checked["count"] += 1

    async def change_status(status):
        conn = await open_scoped()
        try:
            assert (
                await conn.execute(
                    "UPDATE raster_assets SET asset_status=$1 WHERE id=$2 AND field_id=$3 AND tenant_id=$4::uuid",
                    status,
                    inserted["id"],
                    field,
                    tenant,
                )
                == "UPDATE 1"
            )
        finally:
            await conn.close()

    async def revoke(args, old_identity, old_anchor):
        assert old_identity == expected_identity
        old_layer = await current_row()
        await change_status("stale")
        with pytest.raises(ConnectionError, match="raster_publication_changed"):
            await db.confirm_asset_versions([(old_layer, "2026-01-01")])
        stale_output = args["output"].parent / "stale"
        with pytest.raises(ValueError, match="ready_asset_required"):
            await bridge.qualify_ready_asset(**dict(args, output=stale_output))
        assert not stale_output.exists()
        checked["stale_rejected"] = True
        # Test-fixture SQL restores READY to simulate a new version without
        # altering bytes. Old generation is still bound to obsolete xmin.
        await change_status("ready")
        with pytest.raises(ConnectionError, match="raster_publication_changed"):
            await db.confirm_asset_versions([(old_layer, "2026-01-01")])
        fresh = await bridge.qualify_ready_asset(
            **dict(args, output=args["output"].parent / "fresh")
        )
        new_identity = fresh["identity"]
        assert new_identity["asset_id"] == old_identity["asset_id"]
        assert new_identity["row_version"] != old_identity["row_version"]
        assert {k: v for k, v in new_identity.items() if k != "row_version"} == {
            k: v for k, v in old_identity.items() if k != "row_version"
        }
        manifest = bridge.verify_bundle(
            args["output"].parent / "fresh", fresh["manifest_sha256"]
        )
        old_manifest = bridge.verify_bundle(args["output"], old_anchor)
        assert manifest["source_cog_sha256"] == old_manifest["source_cog_sha256"]
        assert fresh["manifest_sha256"] != old_anchor
        checked["requalification_bound"] = True
        checked["fresh_row_version"] = new_identity["row_version"]

    async def cleanup():
        conn = await open_scoped()
        try:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM raster_assets WHERE id=$1 AND field_id=$2 AND tenant_id=$3::uuid",
                    inserted["id"],
                    field,
                    tenant,
                )
                await conn.execute(
                    "DELETE FROM fields WHERE field_id=$1 AND tenant_id=$2::uuid",
                    field,
                    tenant,
                )
        finally:
            await conn.close()

    try:
        yield SimpleNamespace(
            db=db,
            tenant=tenant,
            field=field,
            foreign=foreign,
            verify=lambda generation: asyncio.run(verify(generation)),
            revoke=lambda args, generation, anchor: asyncio.run(
                revoke(args, generation, anchor)
            ),
            label="real restricted PG16/PostGIS READY row; canonical owner API",
            report=lambda: {
                "unified_pg16_minio_identity": True,
                "scope": "synthetic local READY COG mirrored to MinIO and bound remote Zarr; not a remote source row or production publisher",
                "catalogue_identity": expected_identity,
                "product_identity_key": product_key,
                "real_pg_checks": checked["count"],
                "pg_role": role,
                "foreign_tenant_rejected": True,
                "stale_generation_rejected": checked["stale_rejected"],
                "new_row_version_requalified": checked["requalification_bound"],
                "fresh_row_version": checked["fresh_row_version"],
            },
        )
    finally:
        asyncio.run(cleanup())


@pytest.mark.integration
def test_live_restricted_pg16_minio_cog_zarr_dask_identity(tmp_path, monkeypatch):
    if (
        os.getenv("GEO_R16_PG_LIVE_REQUIRED") != "1"
        and os.getenv("GEO_R16_UNIFIED_LIVE_REQUIRED") != "1"
    ):
        pytest.skip("requires unified disposable PG16/PostGIS and MinIO runner")
    _disposable_dsn(os.environ)  # fail before opening any object store
    _run_minio_roundtrip(tmp_path, monkeypatch, _restricted_catalogue)
