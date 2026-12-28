"""Cross-check durable current observations with the actual RLS role and GeoTIFFs."""

import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import asyncpg
import db_persist
import ndvi_batch
import ndvi_revision
import numpy as np
import pytest
import raster_security_context as security
import raster_settings
import rasterio
from fastapi import HTTPException
from rasterio.transform import from_origin
from routers import fields, observation_feed

DSN = os.getenv("RASTER_TEST_DATABASE_URL")


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
def test_current_and_batch_recheck_catalog_ownership_and_asset_state(tmp_path, monkeypatch):
    monkeypatch.setattr(db_persist, "DATABASE_URL", DSN)
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "test-batch")
    monkeypatch.setenv("RASTER_NDVI_BATCH_READ", "1")
    tenant, other = str(uuid4()), str(uuid4())
    fid, empty, foreign = [uuid4().hex for _ in range(3)]
    today = datetime.now(UTC).date()
    since = (today - timedelta(days=45)).isoformat()

    async def batch(*ids):
        request = ndvi_batch.CurrentFields(field_ids=list(ids))
        return await observation_feed.current_ndvi_batch(request, "test-batch")

    async def compare(scene, expected, age=2):
        result = await batch(empty, fid)
        assert result["tenant_id"] == tenant
        missing, row = result["observations"]
        assert missing == {"field_id": empty, "point": None}
        assert row["field_id"] == fid and "file://" not in str(result)
        single = await fields.field_timeseries(
            fid, index="ndvi", dates="", grid=16, since=since, latest=1, validated_ndvi=True
        )
        if scene is None:
            assert single["available"] is False and row["point"] is None
            return
        assert single["available"] is True
        named = {"product_identity_key": scene, "mean": expected}
        assert single["points"][0]["published_observation"] == named
        for point in (single["points"][0], row["point"]):
            assert point["scene_id"] == scene
            assert point["datetime"] == (today - timedelta(days=age)).isoformat()
            assert point["mean"] == expected
            assert point["quality_gate_passed"] is True

    async def run():
        conn = await asyncpg.connect(DSN)
        scope = security.REQ_TENANT.set(tenant)

        async def use(owner):
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", owner)

        async def insert(
            scene,
            value,
            age=2,
            quality=80,
            algorithm="test-v1",
            cloud=0.0,
            mask=None,
            applied=True,
            coverage=1.0,
            share=0.9375,
        ):
            uri = tmp_path / (scene + ".tif")
            with rasterio.open(
                uri,
                "w",
                driver="GTiff",
                width=16,
                height=16,
                count=1,
                dtype="float32",
                crs="EPSG:32638",
                transform=from_origin(410000, 1550000, 10, 10),
                nodata=-9999,
            ) as ds:
                a = np.full((16, 16), value, dtype="float32")
                a[0] = -9999
                ds.write(a, 1)
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                  index_name,cog_uri,algorithm_version,provenance,asset_status,product_identity_key,
                  quality_score,valid_pixel_ratio,coverage_ratio,geometry_revision,field_geometry_hash,
                  processing_job_id,cloud_pct,qa_mask_version)
                VALUES ($1::text,$2::uuid,$3,$4,'ndvi',$5,$6,$11::jsonb,'ready',$7::text,$8,$12,1,1,
                  $1,$7,$9,$10)""",
                fid,
                tenant,
                scene,
                today - timedelta(days=age),
                uri.as_uri(),
                algorithm,
                uuid4().hex,
                quality,
                cloud,
                mask,
                json.dumps(
                    ({"stats": {"cloud_mask_applied": applied}} if mask else {})
                    | ({"field_coverage": {"valid_pixel_ratio": coverage}} if coverage else {})
                    | {
                        "observation_payload": {
                            "product_identity_key": scene,
                            "stats": {"mean": value},
                        }
                    }
                ),
                share,
            )
            return uri.as_uri()

        try:
            assert await conn.fetchval("SELECT row_security_active('raster_assets')")
            for field, owner in ((foreign, other), (empty, tenant), (fid, tenant)):
                await use(owner)
                await conn.execute(
                    "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                    field,
                    owner,
                )
            with pytest.raises(HTTPException) as err:
                await batch(fid, foreign)
            assert err.value.status_code == 403
            await insert("outside", 0.6, age=46)
            await insert("future", 0.6, age=-1)
            await insert("unverified", 0.8, age=0, algorithm=ndvi_revision.SIGNED_NATIVE)
            await insert("cloud", -9999, age=1)
            await compare(None, None)
            await insert("boundary", -0.25, age=45)
            await compare("boundary", -0.25, age=45)
            uri = await insert("zero", 0)
            await compare("zero", 0.0)
            # A different worker publishes a better asset while both caches still have zero.
            lid = "previous_" + fid
            monkeypatch.setitem(fields._field_layers, fid, [lid])
            monkeypatch.setitem(
                fields._layers,
                lid,
                dict(
                    field_id=fid,
                    tenant_id=tenant,
                    cog_url=uri,
                    index="ndvi",
                    scene_id="zero",
                    acquisition_date=(today - timedelta(days=2)).isoformat(),
                    asset_status="ready",
                    algorithm_version="test-v1",
                    valid_pixel_ratio=0.9375,
                    coverage_ratio=1.0,
                    cloud_pct=0.0,
                ),
            )
            await insert("replacement", 0.625, quality=95)
            await compare("replacement", 0.625)
            # A cloud share below nothing is unknown: it does not outrank a measured one, which
            # would leave this day refused and an older one shown for it.
            await insert("clean", 0.5, age=1, quality=95, cloud=5, mask="sentinel2_scl/1")
            await insert("impossible", 0.9, age=1, quality=95, cloud=-50)
            await insert("overfull", 0.9, age=1, quality=95, cloud=180)
            await compare("clean", 0.5, age=1)
            # Newer, and cloudy with no mask on record: the last reading that can be trusted stays.
            await insert("covered", 0.7, age=0, cloud=100)
            await compare("clean", 0.5, age=1)
            await conn.execute("DELETE FROM raster_assets WHERE scene_id='covered'")
            # A mask that was asked for and not applied took no cloud out.
            await insert("asked", 0.7, age=0, cloud=100, mask="sentinel2_scl/1", applied=False)
            await compare("clean", 0.5, age=1)
            await conn.execute("DELETE FROM raster_assets WHERE scene_id='asked'")
            # The word true is no receipt that a mask was applied, nor is a one.
            for word in ("true", "TRUE", 1):
                await insert("word", 0.7, age=0, cloud=1, mask="sentinel2_scl/1", applied=word)
                await compare("clean", 0.5, age=1)
                await conn.execute("DELETE FROM raster_assets WHERE scene_id='word'")
            # Nor is a sentence about the share the measurement itself.
            for share in ('{"valid_pixel_ratio": 1.0}', "null", None, [1.0]):
                await insert("sentence", 0.7, age=0)
                await conn.execute(
                    "UPDATE raster_assets SET provenance=$1::jsonb WHERE scene_id='sentence' "
                    "AND field_id=$2",
                    json.dumps({"field_coverage": share}),
                    fid,
                )
                await compare("clean", 0.5, age=1)
                await conn.execute("DELETE FROM raster_assets WHERE scene_id='sentence'")
            # Nothing says whether there was cloud; then a scene that covers half of the field.
            await insert("silent", 0.7, age=0, cloud=None)
            await compare("clean", 0.5, age=1)
            await conn.execute("DELETE FROM raster_assets WHERE scene_id='silent'")
            await insert("half", 0.7, age=0, coverage=0.5)
            await compare("clean", 0.5, age=1)
            await conn.execute("DELETE FROM raster_assets WHERE scene_id='half'")
            # Every pixel it has is valid; nothing says how much of the field it covers.
            await insert("unmeasured", 0.7, age=0, coverage=None, share=1.0)
            await compare("clean", 0.5, age=1)
            await conn.execute("DELETE FROM raster_assets WHERE scene_id='unmeasured'")
            listed = await db_persist.list_available_asset_dates(fid, tenant)
            assert ("clean", 5) in {(row["scene_id"], row["cloud_pct"]) for row in listed}
            # Lab 2091-v1, B08 and B10. An image nobody scored does not outrank a scored one, and one
            # without a valid pixel is no image of its day. Both are newer rows of a newer day, and all
            # three name the mask that took their cloud out, so only the choice of row can fail here.
            scl = "sentinel2_scl/1"
            await insert("scored", 0.4, age=0, quality=50, cloud=5, mask=scl)
            await insert("unscored", 0.9, age=0, quality=None, cloud=5, mask=scl)
            await insert("sightless", 0.9, age=0, quality=99, cloud=5, mask=scl, share=0)
            await compare("scored", 0.4, age=0)
            await conn.execute(
                "DELETE FROM raster_assets WHERE field_id=$1 AND acquisition_date=$2", fid, today
            )
            # Two images equal in every respect: the list names the scene the map shows.
            for scene in ("earlier", "later"):
                await insert(scene, 0.3, age=3, quality=90, cloud=2)
            day = (today - timedelta(days=3)).isoformat()
            shown = await db_persist.fetch_latest_asset(fid, "ndvi", day, tenant_id=tenant)
            listed = await db_persist.list_available_asset_dates(fid, tenant)
            assert shown["scene_id"] == "later"
            assert [row["scene_id"] for row in listed if row["date"] == day] == ["later"]
            # A page of the timeline holds its first day and not its last, which the next one holds.
            older = await db_persist.list_asset_dates(fid, "ndvi", tenant_id=tenant, before=day)
            newer = await db_persist.list_asset_dates(fid, "ndvi", tenant_id=tenant, since=day)
            assert older and day not in older and newer[0] == day
            assert older + newer == await db_persist.list_asset_dates(fid, "ndvi", tenant_id=tenant)
            # The store answers the connection and refuses the query: neither "no imagery" nor
            # an older day. Every table is out of reach of this search path.
            lost = DSN + ("&" if "?" in DSN else "?") + "search_path=pg_catalog"
            with monkeypatch.context() as broken:
                broken.setattr(db_persist, "DATABASE_URL", lost)
                for call in (
                    db_persist.list_asset_dates(fid, "ndvi", tenant_id=tenant, required=True),
                    db_persist.fetch_latest_asset(fid, "ndvi", tenant_id=tenant, required=True),
                ):
                    with pytest.raises(ConnectionError, match="raster_lookup_failed"):
                        await call
                assert await db_persist.list_asset_dates(fid, "ndvi", tenant_id=tenant) == []
                assert await db_persist.fetch_latest_asset(fid, "ndvi", tenant_id=tenant) is None
                with pytest.raises(HTTPException) as err:
                    await batch(fid)
                assert (err.value.status_code, err.value.detail) == (503, "raster_lookup_failed")
            await conn.execute(
                "UPDATE raster_assets SET asset_status='stale' WHERE field_id=$1", fid
            )
            await compare(None, None)
            two_days_ago = (today - timedelta(days=2)).isoformat()

            async def proved(**window):
                gone = await fields.field_timeseries(
                    fid, index="ndvi", grid=16, latest=1, validated_ndvi=True, **window
                )
                assert gone["points"] == []
                return gone["absence_confirmed"]

            assert await proved(dates="") is True
            assert await proved(dates=two_days_ago) is False  # not the store's list of its days
            # An image processed again waits for its publication over its own ready row.
            for status in ("pending", "failed"):
                await conn.execute(
                    "UPDATE raster_assets SET asset_status=$2 WHERE field_id=$1"
                    " AND scene_id='later' AND acquisition_date=$3",
                    fid,
                    status,
                    today - timedelta(days=3),
                )
                assert await proved(dates="") is False
                assert await proved(dates="", since=two_days_ago) is True
                assert await proved(dates="", before=day) is True
                assert await proved(dates="", since=day, before=two_days_ago) is False
            # Nobody measured how much of it is valid: it may have pixels.
            await conn.execute(
                "UPDATE raster_assets SET valid_pixel_ratio=NULL WHERE field_id=$1"
                " AND asset_status='failed'",
                fid,
            )
            assert await proved(dates="") is False
            # One without a single pixel of the field is read, and refused.
            await conn.execute(
                "UPDATE raster_assets SET valid_pixel_ratio=0 WHERE field_id=$1"
                " AND asset_status='failed'",
                fid,
            )
            assert await proved(dates="") is True
            with monkeypatch.context() as broken:
                broken.setattr(db_persist, "DATABASE_URL", lost)
                with pytest.raises(ConnectionError, match="raster_lookup_failed"):
                    await db_persist.has_unpublished_asset(fid, "ndvi", tenant_id=tenant)
                broken.setattr(db_persist, "DATABASE_URL", "")
                with pytest.raises(ConnectionError, match="raster_store_unavailable"):
                    await db_persist.has_unpublished_asset(fid, "ndvi", tenant_id=tenant)
            # A long archive: more newer days than one lookup lists do not hide the day asked for.
            kept = today - timedelta(days=1500)
            await insert("kept", 0.5, age=1500)
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                     index_name,cog_uri,asset_status,product_identity_key,valid_pixel_ratio)
                   SELECT $1::text,$2::uuid,'long'||n,$3::date-n,'ndvi','file:///none','ready',
                     $1||'long'||n,0.9 FROM generate_series(1,802) n""",
                fid,
                tenant,
                today - timedelta(days=100),
            )
            the_day = dict(
                since=kept.isoformat(), before=(kept + timedelta(days=1)).isoformat(), dates=""
            )
            found = await fields.field_timeseries(
                fid, index="ndvi", grid=16, latest=1, validated_ndvi=True, **the_day
            )
            assert [(p["datetime"], p["mean"]) for p in found["points"]] == [
                (kept.isoformat(), 0.5)
            ]
            await conn.execute(
                "UPDATE raster_assets SET asset_status='stale' WHERE field_id=$1"
                " AND scene_id='kept'",
                fid,
            )
            gone = await fields.field_timeseries(
                fid, index="ndvi", grid=16, latest=1, validated_ndvi=True, **the_day
            )
            assert gone["absence_confirmed"] is True and gone["imagery_outside_window"] is True
            monkeypatch.setitem(security._field_owner_cache, fid, (tenant, time.monotonic() + 300))
            await conn.execute("DELETE FROM fields WHERE field_id=$1", fid)
            await use(other)
            await conn.execute(
                "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                fid,
                other,
            )
            with pytest.raises(HTTPException) as err:
                await fields.field_timeseries(
                    fid, index="ndvi", dates="", grid=16, validated_ndvi=True
                )
            assert err.value.status_code == 403
            with pytest.raises(HTTPException) as err:
                await batch(fid)
            assert err.value.status_code == 403
        finally:
            security.REQ_TENANT.reset(scope)
            try:
                for owner in (tenant, other):
                    await use(owner)
                    await conn.execute(
                        "DELETE FROM raster_assets WHERE field_id=$1 AND tenant_id=$2::uuid",
                        fid,
                        owner,
                    )
                    await conn.execute(
                        "DELETE FROM fields WHERE field_id=ANY($1::text[]) AND tenant_id=$2::uuid",
                        [fid, empty, foreign],
                        owner,
                    )
            finally:
                await conn.close()

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
def test_batch_sql_rejects_misbound_rows_before_the_reader():
    """Probe the joins independently of the real table's additional RLS fence.

    Only this connection sees the synthetic temporary table. All queries against
    public.fields and the owner function keep the restricted role and RLS.
    """

    async def run():
        con = await asyncpg.connect(DSN, statement_cache_size=0)
        owner, other = str(uuid4()), str(uuid4())
        field, orphan = uuid4().hex, uuid4().hex
        end = datetime.now(UTC).date()
        start = end - timedelta(days=45)
        try:
            async with con.transaction():
                await con.execute("SELECT set_config('app.current_tenant',$1,true)", owner)
                await con.execute(
                    "INSERT INTO public.fields(field_id,tenant_id,name) VALUES($1,$2::uuid,$3)",
                    field,
                    owner,
                    "Batch SQL " + field,
                )
                await con.execute(
                    "CREATE TEMP TABLE raster_assets ON COMMIT DROP AS "
                    "SELECT * FROM public.raster_assets WITH NO DATA"
                )
                await con.executemany(
                    """INSERT INTO pg_temp.raster_assets
                    (field_id,tenant_id,acquisition_date,index_name,asset_status,cog_uri,
                     algorithm_version,valid_pixel_ratio,scene_id,quality_score)
                    VALUES ($1,$2,$3,'ndvi',$4,'file:///test.tif','test-v1',1,$5,$6)""",
                    [
                        (field, owner, start, "ready", "first", 10),
                        (field, owner, end, "ready", "last", 10),
                        (field, owner, end, "ready", "worse", 1),
                        (field, other, end, "ready", "foreign", 99),
                        (field, owner, end, "stale", "withdrawn", 100),
                        (orphan, owner, end, "ready", "no-owner", 98),
                        (field, owner, start - timedelta(days=1), "ready", "old", 90),
                        (field, owner, end + timedelta(days=1), "ready", "future", 90),
                    ],
                )
                rows = await con.fetch(ndvi_batch._QUERY, [field, orphan], owner, start, end)
                assert [(r["scene_id"], r["owned"]) for r in rows if r["fid"] == field] == [
                    ("last", True),
                    ("first", True),
                ]
                (no_owner,) = [r for r in rows if r["fid"] == orphan]
                assert no_owner["owned"] is not True and no_owner["cog_uri"] is None
                await con.execute(
                    "DELETE FROM public.fields WHERE field_id=$1 AND tenant_id=$2", field, owner
                )
        finally:
            await con.close()

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
def test_the_job_prepares_every_named_tenant_and_only_its_own_fields(tmp_path, monkeypatch):
    """The service itself, started as the restricted role: nobody asks for a preparation."""
    import logging
    import secrets
    from collections import OrderedDict

    import main
    from geo_prepared import Snapshot

    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    tenant, other, unnamed = (str(uuid4()) for _ in range(3))
    for name, value in (
        ("RASTER_NDVI_SNAPSHOT_DIR", str(root)),
        ("RASTER_NDVI_SNAPSHOT_KEY_FILE", str(key)),
        ("RASTER_NDVI_SNAPSHOT_INTERVAL_SECONDS", "30"),
        ("RASTER_NDVI_SNAPSHOT_TENANTS", f"{tenant},{other}"),
        ("RASTER_NDVI_BATCH_READ", "1"),
        ("RASTER_LAYER_EVICT_ENABLED", "false"),
        ("DATABASE_URL", DSN),
    ):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(db_persist, "DATABASE_URL", DSN)
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "test-batch")
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    # The service's own logging takes the root handlers, pytest's among them.
    lines, listener = [], logging.Handler()
    listener.emit = lambda record: lines.append(record.getMessage())
    logger = logging.getLogger("raster-service.prepared")
    monkeypatch.setattr(logger, "handlers", [listener])
    monkeypatch.setattr(logger, "level", logging.INFO)
    day = datetime.now(UTC).date() - timedelta(days=2)
    # More fields than one request may ask for, so that no batch replaces another.
    mine = [f"{uuid4().hex}" for _ in range(120)]
    theirs, taken, hidden = uuid4().hex, uuid4().hex, uuid4().hex
    opened, real = [], rasterio.open
    path = tmp_path / "one.tif"
    with real(
        path,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=1,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(410000, 1550000, 10, 10),
    ) as ds:
        ds.write(np.full((16, 16), 0.25, dtype="float32"), 1)
    monkeypatch.setattr(rasterio, "open", lambda *a, **k: opened.append(a) or real(*a, **k))

    async def ask(owner, ids):
        scope = security.REQ_TENANT.set(owner)
        try:
            request = ndvi_batch.CurrentFields(field_ids=ids)
            result = await observation_feed.current_ndvi_batch(request, "test-batch")
        finally:
            security.REQ_TENANT.reset(scope)
        return {o["point"] and o["point"]["mean"] for o in result["observations"]}

    def held(owner):
        return Snapshot(key.read_bytes()).restore(owner, (root / f"{owner}.ndvi").read_bytes())

    async def started(until):
        """One life of the service, long enough for its first pass."""
        ndvi_batch._summaries.clear()
        opened.clear()
        lines.clear()
        async with main.app.router.lifespan_context(main.app):
            async with asyncio.timeout(60):
                while not lines:
                    await asyncio.sleep(0.02)
            passed = len(opened)
            await until()
        (line,) = lines
        return line, passed

    async def run():
        conn, second = await asyncpg.connect(DSN), await asyncpg.connect(DSN)

        async def use(owner):
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", owner)

        async def asset(field, owner, scene="s", when=day):
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                  index_name,cog_uri,algorithm_version,provenance,asset_status,product_identity_key,
                  quality_score,valid_pixel_ratio,coverage_ratio,geometry_revision,field_geometry_hash,
                  cloud_pct)
                VALUES ($1::text,$2::uuid,$3::text,$4,'ndvi',$5,'test-v1',
                  '{"field_coverage":{"valid_pixel_ratio":1.0}}','ready',
                  $1||$3||($2::uuid)::text,90,1,1,1,$1,0)""",
                field,
                owner,
                scene,
                when,
                path.as_uri(),
            )

        async def answered():
            before = len(opened)
            assert await ask(tenant, mine[:100]) == {0.25}
            assert await ask(tenant, mine[20:]) == {0.25}
            assert await ask(other, [theirs]) == {0.25}
            assert len(opened) == before, "prepared, yet reopened"

        async def nothing():
            pass

        try:
            for owner, fields_of in ((tenant, mine), (other, [theirs, taken]), (unnamed, [hidden])):
                await use(owner)
                for name in fields_of:
                    await conn.execute(
                        "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                        name,
                        owner,
                    )
                    await asset(name, owner)
            await use(tenant)
            await asset(taken, tenant)  # images this tenant has of a field that is not its own
            line, passed = await started(answered)
            assert "tenants=2 fields=122 opened=122 seconds=" in line and passed == 122
            assert (len(held(tenant)), len(held(other))) == (120, 2)
            assert sorted(p.name for p in root.iterdir()) == sorted(
                f"{t}.ndvi" for t in (tenant, other)
            )
            # After a restart they are there before the first request; a new image is the only one
            # that is opened.
            await use(tenant)
            await asset(mine[0], tenant, "newer", day + timedelta(days=1))
            line, passed = await started(answered)
            assert "fields=122 opened=1 " in line and passed == 1 and len(held(tenant)) == 120
            # Another process is at one tenant: this one leaves it alone and prepares the other.
            await second.execute(
                "SELECT pg_advisory_lock(hashtextextended($1, 0))",
                f"sahool:ndvi-snapshot:{tenant}",
            )
            for owner in (tenant, other):
                (root / f"{owner}.ndvi").unlink()
            line, passed = await started(nothing)
            assert "tenants=2 busy=1 fields=2 " in line and passed == 2
            assert [p.name for p in root.iterdir()] == [f"{other}.ndvi"]
            await second.execute("SELECT pg_advisory_unlock_all()")
            # The claim ends with the pass, not with the process.
            await started(lambda: free(second))
        finally:
            for owner in (tenant, other, unnamed):
                await use(owner)
                for table in ("raster_assets", "fields"):
                    await conn.execute(
                        f"DELETE FROM {table} WHERE tenant_id=$1::uuid",  # noqa: S608
                        owner,
                    )
            await conn.close()
            await second.close()

    async def free(conn):
        for owner in (tenant, other):
            key = f"sahool:ndvi-snapshot:{owner}"
            assert await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", key)

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
def test_prepared_figures_follow_the_owner_the_boundary_and_the_image(tmp_path, monkeypatch):
    """The snapshot saves opening the images. It decides nothing about whose field it is."""
    import secrets
    from collections import OrderedDict

    from geo_snapshot_files import configured_files

    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    for name, value in (
        ("RASTER_NDVI_SNAPSHOT_DIR", str(root)),
        ("RASTER_NDVI_SNAPSHOT_KEY_FILE", str(key)),
        ("RASTER_NDVI_BATCH_READ", "1"),
    ):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(db_persist, "DATABASE_URL", DSN)
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "test-batch")
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    tenant, other, fid, foreign = str(uuid4()), str(uuid4()), uuid4().hex, uuid4().hex
    day = datetime.now(UTC).date() - timedelta(days=2)
    opened, real = [], rasterio.open

    def image(name, value):
        with real(
            tmp_path / name,
            "w",
            driver="GTiff",
            width=16,
            height=16,
            count=1,
            dtype="float32",
            crs="EPSG:32638",
            transform=from_origin(410000, 1550000, 10, 10),
        ) as ds:
            ds.write(np.full((16, 16), value, dtype="float32"), 1)
        return (tmp_path / name).as_uri()

    async def answer(field=fid, owner=tenant):
        """What a process started a moment ago says, and how many images it opened."""
        ndvi_batch._summaries.clear()
        ndvi_batch.forget_snapshots()
        opened.clear()
        scope = security.REQ_TENANT.set(owner)
        try:
            request = ndvi_batch.CurrentFields(field_ids=[field])
            result = await observation_feed.current_ndvi_batch(request, "test-batch")
        finally:
            security.REQ_TENANT.reset(scope)
        point = result["observations"][0]["point"]
        return point and point["mean"], len(opened)

    async def run():
        conn = await asyncpg.connect(DSN)

        async def use(owner):
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", owner)

        async def field(name, owner):
            await use(owner)
            await conn.execute(
                "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                name,
                owner,
            )

        try:
            await field(foreign, other)
            await field(fid, tenant)
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                  index_name,cog_uri,algorithm_version,provenance,asset_status,product_identity_key,
                  quality_score,valid_pixel_ratio,coverage_ratio,geometry_revision,field_geometry_hash,
                  cloud_pct)
                VALUES ($1::text,$2::uuid,'s',$3,'ndvi',$4,'test-v1',
                  '{"field_coverage":{"valid_pixel_ratio":1.0}}','ready',$1,90,1,1,1,$1,0)""",
                fid,
                tenant,
                day,
                image("one.tif", 0.25),
            )
            monkeypatch.setattr(rasterio, "open", lambda *a, **k: opened.append(a) or real(*a, **k))
            with configured_files() as store:
                scope = security.REQ_TENANT.set(tenant)
                try:
                    with pytest.raises(HTTPException) as err:
                        await store.prepare(tenant, [fid, foreign])
                    assert err.value.status_code == 403 and not list(root.iterdir())
                    assert await store.prepare(tenant, [fid]) == 1
                finally:
                    security.REQ_TENANT.reset(scope)
                assert await answer() == (0.25, 0)
                with pytest.raises(HTTPException) as err:
                    await answer(owner=other)
                assert err.value.status_code == 403
                # The boundary moved: what was prepared for the old one is not used.
                await conn.execute(
                    "UPDATE raster_assets SET geometry_revision=2 WHERE field_id=$1", fid
                )
                assert await answer() == (0.25, 1)
                await conn.execute(
                    "UPDATE raster_assets SET geometry_revision=1 WHERE field_id=$1", fid
                )
                assert await answer() == (0.25, 0)
                image("one.tif", 0.75)  # another file under the same name
                assert await answer() == (0.75, 1)
                await conn.execute(
                    "UPDATE raster_assets SET asset_status='stale' WHERE field_id=$1", fid
                )
                assert await answer() == (None, 0)
        finally:
            for owner in (tenant, other):
                await use(owner)
                for table in ("raster_assets", "fields"):
                    await conn.execute(
                        f"DELETE FROM {table} WHERE field_id=ANY($1::text[])",  # noqa: S608
                        [fid, foreign],
                    )
            await conn.close()

    asyncio.run(run())


def _with_versions(tmp_path, monkeypatch, steps):
    """The store's own choice of versions, as the restricted role; the checks of the unit case."""
    import json

    import raster_field_runtime as runtime
    import test_cache_qualification as files
    import test_replaced_image as replaced
    from routers import observability

    monkeypatch.setattr(db_persist, "DATABASE_URL", DSN)
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "service")
    monkeypatch.setattr(observability, "AGENT_TOKEN", "service")
    if "main" in sys.modules:
        monkeypatch.setattr(sys.modules["main"], "AGENT_TOKEN", "service")
    monkeypatch.setenv("RASTER_NDVI_BATCH_READ", "1")
    tenant, field, neighbour = str(uuid4()), uuid4().hex, uuid4().hex

    async def run():
        conn = await asyncpg.connect(DSN)
        scope = security.REQ_TENANT.set(tenant)

        async def add(fid, day, value, name, algorithm=ndvi_revision.LEGACY_NATIVE):
            path = tmp_path / f"{fid}-{name}.tif"
            files._write(path, value)
            scene = "cdse:sh:" + day.replace("-", "")
            mask = "cdse-native-scl-datamask/2"
            receipt = {
                "scene_id": scene,
                "algorithm_version": algorithm,
                "qa_mask_version": mask,
                "acquisition_datetime": day + "T07:00:00Z",
                "input_checksum": "a" * 64,
                "request_sha256": "b" * 64,
                "native_valid_pixels": 20,
            }
            provenance = {
                "provider": "cdse",
                "current_cog_uri": path.as_uri(),
                "field_coverage": {"valid_pixel_ratio": 1.0},
                "stats": {"cloud_mask_applied": True, "cdse_native_qa": receipt},
            }
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                  index_name,cog_uri,algorithm_version,qa_mask_version,provenance,asset_status,
                  product_identity_key,quality_score,valid_pixel_ratio,coverage_ratio,
                  geometry_revision,field_geometry_hash)
                VALUES ($1::text,$2::uuid,$3,$4,'ndvi',$5,$6,$7,$8::jsonb,'ready',$9,0.9,0.9,1,1,'g')""",
                fid,
                tenant,
                scene,
                datetime.fromisoformat(day).date(),
                path.as_uri(),
                algorithm,
                mask,
                json.dumps(provenance),
                uuid4().hex,
            )
            return path

        try:
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            assert await conn.fetchval("SELECT row_security_active('raster_assets')")
            for fid in (field, neighbour):
                await conn.execute(
                    "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                    fid,
                    tenant,
                )
            await add(field, replaced.OLDEST, 0.2, "oldest")
            await add(field, replaced.OLDER, 0.3, "older")
            await add(neighbour, replaced.DAY, 0.25, "own")
            await steps(conn, add, field, neighbour)
        finally:
            security.REQ_TENANT.reset(scope)
            for fid in (field, neighbour):
                for layer in runtime._field_layers.pop(fid, ()):
                    runtime._layers.pop(layer, None)
            for table in ("raster_assets", "fields"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant_id=$1::uuid", tenant)  # noqa: S608
            await conn.close()

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_the_catalogue_keeps_a_replaced_version_out_of_every_decision(tmp_path, monkeypatch, how):
    import test_cache_qualification as files
    import test_replaced_image as replaced

    async def steps(conn, add, field, neighbour):
        async def receipt(applied):
            assert "UPDATE 1" == await conn.execute(
                """UPDATE raster_assets SET provenance=
                jsonb_set(provenance,'{stats,cloud_mask_applied}',$2::jsonb)
                WHERE field_id=$1 AND cog_uri=$3""",
                field,
                json.dumps(applied),
                newest.as_uri(),
            )

        await add(field, replaced.DAY, 0.4, "replaced")
        newest = await add(field, replaced.DAY, 0.6, "newest", ndvi_revision.SIGNED_NATIVE)
        await replaced.healthy(field, 0.6)
        await receipt("true")  # the word is no receipt: the signed image is not taken
        await replaced.healthy(field, 0.4)
        await receipt(True)
        await replaced.healthy(field, 0.6)
        replaced.spoil(newest, how)
        await replaced.check(field, neighbour, how)
        files._write(newest, 0.7)
        await replaced.healthy(field, 0.7)

    _with_versions(tmp_path, monkeypatch, steps)


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
@pytest.mark.parametrize("fails", ["the database", "the image query"])
def test_an_image_withdrawn_elsewhere_is_not_decided_on_in_an_outage(tmp_path, monkeypatch, fails):
    """The owner is still known to this worker; only the images cannot be asked for."""
    import raster_read_pool
    import test_replaced_image as replaced

    connect = raster_read_pool.connect

    async def without_the_table(*args):
        conn = await connect(*args)
        await conn.execute("SET search_path = pg_catalog")
        return conn

    async def steps(conn, add, field, neighbour):
        await add(field, replaced.DAY, 0.4, "first")
        await replaced.healthy(field, 0.4)
        replaced.made_here(field)
        withdraw = """UPDATE raster_assets SET asset_status='stale'
            WHERE field_id=$1 AND acquisition_date=$2"""
        day = datetime.fromisoformat(replaced.DAY).date()
        assert await conn.execute(withdraw, field, day) == "UPDATE 1"
        with monkeypatch.context() as outage:
            if fails == "the database":
                outage.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
            else:
                outage.setattr(raster_read_pool, "connect", without_the_table)
            await replaced.unconfirmed(field, 0.4)
        await replaced.withdrawn(field)

    _with_versions(tmp_path, monkeypatch, steps)


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
@pytest.mark.parametrize("how", ["corrupt", "missing"])
@pytest.mark.parametrize(
    "algorithm",
    [ndvi_revision.LEGACY_NATIVE, ndvi_revision.SIGNED_NATIVE, "another-producer/1"],
)
def test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file(
    tmp_path, monkeypatch, algorithm, how
):
    """The row is pointed at a new file, as a reprocess does it, then withdrawn."""
    import test_cache_qualification as files
    import test_replaced_image as replaced
    from routers import tiles

    async def issued():
        """The tile address given out for this worker's own copy."""
        return (await tiles.get_tile("replaced-job", 14, 10205, 7547)).status_code

    async def steps(conn, add, field, neighbour):
        await add(field, replaced.DAY, 0.4, "first", algorithm)
        await replaced.healthy(field, 0.4)
        replaced.made_here(field)
        path = tmp_path / "rewritten.tif"
        files._write(path, 0.6)
        change = """UPDATE raster_assets SET cog_uri=$2::text, provenance=
            jsonb_set(provenance,'{current_cog_uri}',to_jsonb($2::text))
            WHERE field_id=$1 AND acquisition_date=$3"""
        day = datetime.fromisoformat(replaced.DAY).date()
        assert await issued() == 200
        assert await conn.execute(change, field, path.as_uri(), day) == "UPDATE 1"
        await replaced.refusal(issued(), 404, "طبقة غير موجودة")  # no field request has come
        replaced.made_here(field)
        await replaced.healthy(field, 0.6)
        replaced.spoil(path, how)
        await replaced.named_unreadable(field, how)
        files._write(path, 0.7)
        await replaced.healthy(field, 0.7)
        replaced.made_here(field)
        withdraw = "UPDATE raster_assets SET asset_status='stale' WHERE field_id=$1 AND cog_uri=$2"
        assert await conn.execute(withdraw, field, path.as_uri()) == "UPDATE 1"
        await replaced.withdrawn(field)

    _with_versions(tmp_path, monkeypatch, steps)


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_an_older_radar_image_does_not_answer_for_the_latest(tmp_path, monkeypatch, how):
    """The newest ``rvi`` image cannot be read. The store holds a ``sar`` image: older, then newer."""
    import test_replaced_image as replaced
    import test_sar_rvi_units as radar
    from routers import observability

    async def rvi(field, date="latest"):
        answer = await observability.field_indices(
            field, date=date, indices="rvi", cloud_cover=None, x_agent_token="service"
        )
        return answer["rvi"], answer.get("unavailable")

    async def steps(conn, add, field, neighbour):
        async def image(index, day, vh):
            path = tmp_path / f"{index}-{day}.tif"
            radar._sar_cog(path, radar.VV, vh, ("linear", "linear"))
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                  index_name,cog_uri,algorithm_version,provenance,asset_status,product_identity_key,
                  quality_score,valid_pixel_ratio,coverage_ratio)
                SELECT $1::text,tenant_id,'s1-' || $2::text,$3,$2::text,$4,'radar/1','{}','ready',
                  $5,90,1,1 FROM fields WHERE field_id=$1""",
                field,
                index,
                datetime.fromisoformat(day).date(),
                path.as_uri(),
                uuid4().hex,
            )
            return path

        unreadable = (None, {"rvi": "raster_image_unreadable"})
        of_sar = pytest.approx(radar.EXPECTED, abs=1e-4)
        newest = await image("rvi", replaced.DAY, 0.01)
        await image("sar", replaced.OLDER, radar.VH)
        figure, unavailable = await rvi(field)
        assert figure == pytest.approx(4 * 0.01 / 0.11, abs=1e-4) and unavailable is None
        replaced.spoil(newest, how)
        assert await rvi(field) == unreadable
        assert await rvi(field, replaced.DAY) == unreadable
        assert await rvi(field, replaced.OLDER) == (of_sar, None)
        await image("sar", replaced.DAY, radar.VH)
        assert await rvi(field) == await rvi(field, replaced.DAY) == (of_sar, None)

    _with_versions(tmp_path, monkeypatch, steps)


@pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL and fields with tenant RLS")
def test_an_issued_address_stands_on_the_ready_row_of_its_own_file():
    """Each condition alone, without the row security that hides another tenant's rows anyway."""
    import raster_layer_publication as publication

    async def run():
        con = await asyncpg.connect(DSN, statement_cache_size=0)
        owner, other = str(uuid4()), str(uuid4())
        rows = [
            (owner, "f", "ready", "file:///whole.tif", 1.0),
            (owner, "f", "ready", "file:///not-measured.tif", None),
            (owner, "f", "ready", "file:///empty.tif", 0.0),
            (owner, "f", "pending", "file:///pending.tif", 1.0),
            (owner, "f", "stale", "file:///withdrawn.tif", 1.0),
            (owner, "g", "ready", "file:///other-field.tif", 1.0),
            (other, "f", "ready", "file:///other-tenant.tif", 1.0),
        ]
        try:
            async with con.transaction():
                await con.execute(
                    "CREATE TEMP TABLE raster_assets ON COMMIT DROP AS "
                    "SELECT * FROM public.raster_assets WITH NO DATA"
                )
                await con.executemany(
                    """INSERT INTO pg_temp.raster_assets
                    (tenant_id,field_id,asset_status,cog_uri,valid_pixel_ratio)
                    VALUES ($1,$2,$3,$4,$5)""",
                    rows,
                )
                served = [
                    row[3]
                    for row in rows
                    if await con.fetchval(publication._OWN_FILE, owner, "f", row[3])
                ]
        finally:
            await con.close()
        assert served == ["file:///whole.tif", "file:///not-measured.tif"]

    asyncio.run(run())
