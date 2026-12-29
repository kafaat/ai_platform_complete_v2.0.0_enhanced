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


@pytest.mark.parametrize("staged", [False, True])
def test_a_corrected_capture_day_moves_the_image_and_no_day_moves_nothing(monkeypatch, staged):
    """The day is no part of the product's key: processed again with the right one, the same row
    must leave the wrong day, where its observation and its inspection no longer are."""
    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t = str(uuid4())
        p = product(t, "fld_flown")

        async def store(uri, day):
            status = "pending" if staged else "ready"
            assert await db.insert_raster_asset(
                **args(p, uri, acquisition_date=day, asset_status=status)
            )
            target = {"tenant_id": t, "product_identity_key": p.key(), "cog_uri": uri}
            assert not staged or await db.set_raster_asset_status(**target, status="ready")

        async def shown(day):
            seen = await db.fetch_latest_asset(p.field_id, p.indicator, day, tenant_id=t)
            return seen and seen["cog_url"]

        try:
            await store("file:///wrong.tif", "2025-03-15")
            await store("file:///right.tif", "2025-03-14")
            assert len(await rows(t)) == 1
            assert await shown("2025-03-14") == "file:///right.tif"
            assert await shown("2025-03-15") is None
            await store("file:///no-day.tif", None)
            assert await shown("2025-03-14") == "file:///no-day.tif"
        finally:
            await clear(t)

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


@pytest.mark.parametrize("staged", [False, True])
def test_a_product_keyed_by_an_older_release_leaves_the_map_too(monkeypatch, staged):
    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t = str(uuid4())
        plain = product(t, "fld_older_release")
        said = replace(plain, input_digest="offset -0.1")
        # The key before the field was in it, and the one before the provider was: the second says
        # nothing of whose image it is, so the row has to.
        old = {
            plain.previous_key(): ("fld_older_release", "element84", "stale"),
            plain.legacy_key(): ("fld_older_release", "ELEMENT84", "stale"),
        }
        kept = {
            plain.legacy_key(): ("fld_older_release", "cdse", "ready"),
            plain.previous_key(): ("fld_another", "element84", "ready"),
        }
        try:
            for former in (old, kept):
                await clear(t)
                for key, (field, provider, _) in former.items():
                    row = args(
                        plain, f"file:///{key}.tif", field_id=field, product_identity_key=key
                    )
                    row |= {"previous_product_identity_key": None, "quality_score": 0.95}
                    row |= {
                        "legacy_product_identity_key": None,
                        "provenance": {"provider": provider},
                    }
                    assert await db.insert_raster_asset(**row)
                shared = {
                    "undeclared_product_key": plain.key(),
                    "undeclared_previous_key": plain.previous_key(),
                    "undeclared_legacy_key": plain.legacy_key(),
                }
                new = args(said, "file:///new.tif", asset_status="pending" if staged else "ready")
                assert await db.insert_raster_asset(
                    **new | {"provenance": {"provider": "element84", **shared}}
                )
                if staged:
                    target = {"product_identity_key": said.key(), "cog_uri": "file:///new.tif"}
                    assert await db.set_raster_asset_status(tenant_id=t, status="ready", **target)
                now = {r["product_identity_key"]: r["asset_status"] for r in await rows(t)}
                assert now == {said.key(): "ready"} | {k: v[2] for k, v in former.items()}
        finally:
            await clear(t)

    asyncio.run(run())


@pytest.mark.parametrize("staged", [False, True])
def test_the_calibration_published_last_is_the_shown_one(monkeypatch, staged):
    """Each calibration has a row of its own, and a row keeps its ``created_at``: ranked by that, a
    wrong calibration stayed on the map after the right one was processed again."""
    monkeypatch.setattr(db, "DATABASE_URL", DB)

    async def run():
        t = str(uuid4())
        plain = product(t, "fld_calibrated")
        said = {
            "plain": plain,
            "right": replace(plain, input_digest="offset -0.1"),
            "wrong": replace(plain, input_digest="offset -0.2"),
        }
        # Nothing here is a calibration of that image.
        others = [
            replace(plain, field_id="fld_neighbour"),
            replace(plain, scene_id="another-scene"),
            replace(plain, qa_mask_version="mask/2"),
        ]

        async def store(p, uri, *, valid=1.0):
            shared = replace(p, input_digest=None).key()
            evidence = {"provider": p.provider, "current_cog_uri": uri}
            changes = {
                "provenance": evidence | {"undeclared_product_key": shared},
                "asset_status": "pending" if staged else "ready",
                "valid_pixel_ratio": valid,
                "quality_score": 0.1 if p in others else 0.9,
            }
            assert await db.insert_raster_asset(**args(p, uri, **changes))

        async def promote(p, uri):
            target = {"tenant_id": t, "product_identity_key": p.key(), "cog_uri": uri}
            return await db.set_raster_asset_status(**target, status="ready")

        async def publish(p, uri, *, valid=1.0):
            await store(p, uri, valid=valid)
            assert not staged or await promote(p, uri) is (valid > 0)

        async def status():
            return {r["product_identity_key"]: r["asset_status"] for r in await rows(t)}

        try:
            # A row of the release before this one says nothing of what it shares.
            assert await db.insert_raster_asset(**args(plain, "file:///old.tif"))
            for p in others:
                await publish(p, "file:///" + p.key() + ".tif")
            for n, name in enumerate(["right", "wrong", "right", "plain", "wrong", "plain"]):
                p, uri = said[name], f"file:///{n}.tif"
                await publish(p, uri)
                shown = await db.fetch_latest_asset(p.field_id, "ndvi", "2025-03-15", tenant_id=t)
                of_scene = {q.key() for q in said.values()}
                ready = {k for k, v in (await status()).items() if v == "ready"}
                assert ready & of_scene == {p.key()}, name
                assert ready >= {q.key() for q in others}
                assert shown["cog_url"] == uri
            # An image with no valid pixel is not published, and takes nothing off the map.
            await publish(said["right"], "file:///masked.tif", valid=0.0)
            assert (await status())[plain.key()] == "ready"
            # Two at once leave one, not none.
            for n in range(40):
                pair = [(said[name], f"file:///{name}{n}.tif") for name in ("right", "wrong")]
                await asyncio.gather(*(store(*one) for one in pair))
                if staged:
                    assert all(await asyncio.gather(*(promote(*one) for one in pair)))
                now = await status()
                assert sorted(now[p.key()] for p, _ in pair) == ["ready", "stale"]
        finally:
            await clear(t)

    asyncio.run(run())
