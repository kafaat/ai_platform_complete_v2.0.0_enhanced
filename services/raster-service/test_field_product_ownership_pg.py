"""Real PostgreSQL: coincident fields must own separate products through retry and upgrade."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import uuid4

import asyncpg
import db_persist as db
import pytest
from indicator_product_identity import ProductIdentity

DB = os.getenv("RASTER_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DB, reason="RASTER_TEST_DATABASE_URL required"),
]


def product(tenant, field):
    return ProductIdentity(
        tenant,
        "same-geometry",
        "same-scene",
        "ndvi",
        "algorithm/1",
        "mask/1",
        provider="element84",
        field_id=field,
    )


def args(p, uri, **changes):
    return (
        dict(
            field_id=p.field_id,
            tenant_id=p.tenant_id,
            scene_id=p.scene_id,
            acquisition_date="2025-03-15",
            satellite="sentinel-2",
            index_name=p.indicator,
            cloud_pct=0.0,
            srid=32638,
            cog_uri=uri,
            bands={},
            nodata=None,
            footprint=None,
            provenance={"provider": p.provider, "current_cog_uri": uri},
            valid_pixel_ratio=1.0,
            algorithm_version=p.algorithm_version,
            qa_mask_version=p.qa_mask_version,
            field_geometry_hash=p.field_geometry_hash,
            product_identity_key=p.key(),
            previous_product_identity_key=p.previous_key(),
            legacy_product_identity_key=p.legacy_key(),
        )
        | changes
    )


@asynccontextmanager
async def conn(tenant):
    c = await asyncpg.connect(DB, statement_cache_size=0)
    try:
        await c.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        yield c
    finally:
        await c.close()


async def rows(tenant):
    async with conn(tenant) as c:
        return await c.fetch(
            "SELECT id,field_id,product_identity_key,cog_uri,asset_status FROM raster_assets WHERE tenant_id=$1::uuid ORDER BY id",
            tenant,
        )


async def clear(tenant):
    async with conn(tenant) as c:
        await c.execute("DELETE FROM raster_assets WHERE tenant_id=$1::uuid", tenant)


def test_coincident_fields_separate_inserts_reads_and_retries(monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t, other = str(uuid4()), str(uuid4())
        a, b = product(t, "fld_same_a"), product(t, "fld_same_b")
        x = product(other, a.field_id)
        try:
            assert len({a.key(), b.key(), x.key()}) == 3 and a.previous_key() == b.previous_key()
            for p in (a, b, x):
                assert await db.insert_raster_asset(**args(p, "file:///" + p.key() + ".tif"))
            assert all(
                await asyncio.gather(
                    *(
                        db.insert_raster_asset(**args(p, "file:///" + p.key() + ".tif"))
                        for p in (a, b, a, b, x)
                    )
                )
            )
            assert len(await rows(t)) == 2 and len(await rows(other)) == 1
            for p in (a, b, x):
                seen = await db.fetch_latest_asset(
                    p.field_id, p.indicator, "2025-03-15", tenant_id=p.tenant_id
                )
                assert seen and seen["cog_url"] == "file:///" + p.key() + ".tif"
            assert await db.fetch_latest_asset(b.field_id, b.indicator, tenant_id=other) is None
            # A caller accidentally handing us the other field's already claimed key
            # cannot overwrite it and cannot report a successful INSERT 0 0.
            assert not await db.insert_raster_asset(
                **args(b, "file:///wrong.tif", product_identity_key=a.key())
            )
            assert (await db.fetch_latest_asset(a.field_id, a.indicator, tenant_id=t))[
                "cog_url"
            ] == "file:///" + a.key() + ".tif"
        finally:
            await clear(t)
            await clear(other)

    asyncio.run(run())


@pytest.mark.parametrize("old", ["provider", "pre_provider"])
def test_forward_repair_only_on_owning_field_and_preserve_row_id(monkeypatch, old):
    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t = str(uuid4())
        a = product(t, "fld_legacy_a")
        b = replace(a, field_id="fld_legacy_b")
        before = a.previous_key() if old == "provider" else a.legacy_key()
        try:
            assert await db.insert_raster_asset(
                **args(
                    a,
                    "file:///legacy.tif",
                    product_identity_key=before,
                    previous_product_identity_key=None,
                    legacy_product_identity_key=None,
                )
            )
            rowid = (await rows(t))[0]["id"]
            assert await db.insert_raster_asset(**args(b, "file:///b.tif"))
            oldrow, newrow = await rows(t)
            assert (
                oldrow["id"] == rowid
                and oldrow["product_identity_key"] == before
                and oldrow["cog_uri"] == "file:///legacy.tif"
            )
            assert newrow["field_id"] == b.field_id
            assert all(
                await asyncio.gather(
                    *(db.insert_raster_asset(**args(a, "file:///renewed.tif")) for _ in range(5))
                )
            )
            own, other = await rows(t)
            assert (own["id"], own["product_identity_key"], own["cog_uri"]) == (
                rowid,
                a.key(),
                "file:///renewed.tif",
            )
            assert (other["product_identity_key"], other["cog_uri"]) == (b.key(), "file:///b.tif")
        finally:
            await clear(t)

    asyncio.run(run())


def test_unattributed_pre_provider_row_is_not_relabelled(monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t = str(uuid4())
        p = product(t, "fld_legacy_unknown")
        try:
            assert await db.insert_raster_asset(
                **args(
                    p,
                    "file:///unknown.tif",
                    product_identity_key=p.legacy_key(),
                    previous_product_identity_key=None,
                    legacy_product_identity_key=None,
                    provenance={},
                )
            )
            assert await db.insert_raster_asset(**args(p, "file:///verified.tif"))
            assert {r["product_identity_key"] for r in await rows(t)} == {p.legacy_key(), p.key()}
        finally:
            await clear(t)

    asyncio.run(run())


def test_legacy_audit_requires_field_evidence_before_tenant_scoped_quarantine(monkeypatch):
    from uuid import UUID

    import observation_outbox
    import observation_sweep

    from scripts.raster_pg.field_asset_ownership import audit

    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t, other = str(uuid4()), str(uuid4())
        try:
            # Simulate the output of the historical geometry-only writer. Include
            # two negative controls without contradictory ownership evidence.
            for tenant in (t, other):
                for name, payload in [
                    ("fld_wrong", {"field_id": "fld_actual", "tenant_id": tenant}),
                    ("fld_good", {"field_id": "fld_good", "tenant_id": tenant}),
                    ("fld_missing", {}),
                ]:
                    p = product(tenant, name)
                    uri = "file:///" + name + ".tif"
                    assert await db.insert_raster_asset(**args(p, uri))
                    if not payload:
                        continue
                    prov = {"observation_payload": payload}
                    if name == "fld_wrong":
                        prov["observation_payload_sha256"] = observation_outbox.payload_sha256(
                            payload
                        )
                        # A new attempt cannot create this inconsistency. Seed the
                        # historical row with SQL to exercise the remediation path.
                        assert not await db.insert_raster_asset(**args(p, uri, provenance=prov))
                        async with conn(tenant) as c:
                            await c.execute(
                                "UPDATE raster_assets SET provenance=$1::jsonb WHERE tenant_id=$2::uuid AND product_identity_key=$3",
                                json.dumps(prov),
                                tenant,
                                p.key(),
                            )
                    else:
                        assert await db.insert_raster_asset(**args(p, uri, provenance=prov))
            # The evidence and digest genuinely agree: only the field link is wrong.
            # No observation from that stale linkage should be queued.
            counts = await observation_sweep.sweep_tenant(t)
            assert counts["found"] == counts["field_mismatch"] == 1 and counts["enqueued"] == 0
            async with conn(t) as c:
                found = await audit(c, UUID(t))
                assert (
                    found["matched"] == 1
                    and found["quarantined"] == 0
                    and found["rows"][0]["field_id"] == "fld_wrong"
                )
                assert found["rows"][0]["payload_field_id"] == "fld_actual"
                assert all(r["asset_status"] == "ready" for r in await rows(t))
                applied = await audit(c, UUID(t), quarantine=True)
                assert applied["matched"] == applied["quarantined"] == 1
                assert (await audit(c, UUID(t), quarantine=True))["matched"] == 0
                assert [(r["field_id"], r["asset_status"]) for r in await rows(t)] == [
                    ("fld_wrong", "stale"),
                    ("fld_good", "ready"),
                    ("fld_missing", "ready"),
                ]
                assert all(r["asset_status"] == "ready" for r in await rows(other))
        finally:
            await clear(t)
            await clear(other)

    asyncio.run(run())
