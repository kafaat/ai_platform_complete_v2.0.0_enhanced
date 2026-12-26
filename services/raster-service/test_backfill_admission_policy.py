"""CDSE discovery admission is scoped to live scan workers, separate from the direct Process worker."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import backfill_admission_policy as policy
import pytest


def test_source_gate_can_override_both_static_selections(monkeypatch):
    import imagery_source_gate
    import raster_settings

    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)
    for static, dynamic in [("element84", "cdse"), ("cdse", "element84")]:
        monkeypatch.setattr(raster_settings, "HISTORICAL_SEARCH_PROVIDER", static)

        async def resolve(selected=dynamic):
            return SimpleNamespace(provider=selected, environment_id="lab", generation=7)

        monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
        assert asyncio.run(policy.historical_selection()) == (dynamic, ["lab", 7])


def test_refuses_missing_or_malformed_partition_fail_closed(monkeypatch):
    tenant, other = str(uuid4()), str(uuid4())
    monkeypatch.setenv("RASTER_ASYNC_BACKFILL_ENABLED", "true")
    monkeypatch.setenv("RASTER_FOLLOWUP_TENANTS", tenant)
    monkeypatch.delenv("RASTER_CDSE_RECOVERY_TENANTS", raising=False)
    monkeypatch.delenv("RASTER_BACKFILL_TENANTS", raising=False)
    assert policy.configured_tenants() == (tenant,)
    assert policy.static_reason(other) == "tenant_not_served"
    monkeypatch.setenv("RASTER_BACKFILL_TENANTS", "broken")
    assert policy.static_reason(tenant) == "invalid_partition_config"
    monkeypatch.setenv("RASTER_ASYNC_BACKFILL_ENABLED", "false")
    assert policy.static_reason(tenant) == "async_disabled"


DSN = os.getenv("RASTER_TEST_DATABASE_URL")


@pytest.mark.skipif(not DSN, reason="requires migrated PostgreSQL")
def test_real_worker_presence_scope_expiry_and_ready_precedence(monkeypatch):
    import db_persist as db
    import radiometry_containment
    import raster_settings
    from imagery_product_identity import canonical_processing_version

    tenant, other = str(uuid4()), str(uuid4())
    field, scene = "fld-history-admission", "cdse:admission"
    monkeypatch.setenv("RASTER_BACKFILL_TENANTS", tenant)
    monkeypatch.setenv("RASTER_ASYNC_BACKFILL_ENABLED", "true")
    monkeypatch.setenv("JOBS_DATABASE_URL", DSN)
    monkeypatch.setattr(db, "DATABASE_URL", DSN)
    monkeypatch.setattr(raster_settings, "HISTORICAL_SEARCH_PROVIDER", "cdse")

    async def work():
        a, b = policy.WorkerPresence(), policy.WorkerPresence()
        conn = await asyncpg.connect(DSN, statement_cache_size=0)

        async def enqueue():
            return await db.enqueue_single_scene_process(
                tenant_id=tenant,
                field_id=field,
                acquisition_date="2026-01-03",
                index_name="ndvi",
                scene_id=scene,
                geometry_revision=1,
            )

        try:
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            assert not await policy.has_live_partition(conn, tenant)
            assert (await enqueue())["reason"] == "worker_not_live"
            assert (
                await conn.fetchval("SELECT count(*) FROM backfill_runs WHERE tenant_id=$1", tenant)
                == 0
            )
            await a.refresh()
            await b.refresh()
            assert await policy.has_live_partition(conn, tenant)
            assert not await policy.has_live_partition(conn, other)
            assert (await policy.blocked(other, conn))["reason"] == "tenant_not_served"
            planned = await enqueue()
            assert planned["run_id"] and planned["item_id"], planned
            import json

            pinned = await conn.fetchval(
                "SELECT cdse_scene_plan FROM backfill_runs WHERE id=$1", planned["run_id"]
            )
            assert json.loads(pinned) == {"pending_catalog": True, "provider": "cdse", "gate": None}
            assert (await enqueue())["status"] == "in_progress"
            # The worker status cannot substitute for a missing asset, even if an old item was persisted.
            await conn.execute(
                "UPDATE backfill_run_items SET status='persisted' WHERE id=$1", planned["item_id"]
            )
            old_run = planned["run_id"]
            planned = await enqueue()
            assert planned["status"] == "planned" and planned["run_id"] != old_run
            await a.close()
            assert await policy.has_live_partition(conn, tenant)
            await b.close()
            assert (await enqueue())["reason"] == "worker_not_live"
            # Holding an old bucket even on a live session is insufficient.
            await conn.execute(
                "SELECT pg_advisory_lock_shared(hashtextextended('sahool/backfill-presence/1:'||$1||':'|| (floor(extract(epoch from clock_timestamp())/90)::bigint-2)::text,0))",
                tenant,
            )
            assert not await policy.has_live_partition(conn, tenant)
            await conn.execute(
                "UPDATE backfill_run_items SET status='failed',error=$2 WHERE id=$1",
                planned["item_id"],
                radiometry_containment.ITEM_ERROR + ":invalid",
            )
            assert (await enqueue())["status"] == "radiometry_unresolved"
            await conn.execute(
                "INSERT INTO raster_assets(tenant_id,field_id,scene_id,index_name,acquisition_date,asset_status,geometry_revision,algorithm_version,provenance) VALUES($1,$2,$3,'ndvi','2026-01-03','ready',1,$4,'{\"field_coverage\":{\"valid_pixel_ratio\":0.9}}')",
                tenant,
                field,
                scene,
                canonical_processing_version(),
            )
            assert (await enqueue())["status"] == "already_ready"
        finally:
            await a.close()
            await b.close()
            for table in ("raster_assets", "backfill_run_items", "backfill_runs"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant_id=$1", tenant)
            await conn.close()

    asyncio.run(work())


def test_http_monthly_refusal_precedes_network_and_run_even_if_gate_overrides(monkeypatch):
    import db_persist as db
    import imagery_source_gate
    import main
    import raster_settings
    from fastapi.testclient import TestClient
    from routers import fields

    tenant = str(uuid4())
    monkeypatch.setattr(main, "AGENT_TOKEN", "test-token")
    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)
    monkeypatch.setattr(raster_settings, "HISTORICAL_SEARCH_PROVIDER", "element84")

    async def resolve():
        return SimpleNamespace(provider="cdse", environment_id="lab", generation=9)

    monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)

    async def fail(*args, **kwargs):
        pytest.fail("unadmitted request reached a provider or created a run")

    for mod, name in [
        (fields, "_stac_search"),
        (fields, "_stac_search_element84"),
        (db, "insert_backfill_run"),
    ]:
        monkeypatch.setattr(mod, name, fail)
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setenv("RASTER_ASYNC_BACKFILL_ENABLED", "false")
    monkeypatch.setenv("RASTER_BACKFILL_TENANTS", tenant)
    client = TestClient(main.app)
    headers = {"x-agent-token": "test-token", "x-tenant-id": tenant}
    req = {
        "tenant_id": tenant,
        "indices": ["ndvi"],
        "preset": "custom",
        "months": 1,
        "dry_run": False,
        "clip_polygon_geojson": {
            "type": "Polygon",
            "coordinates": [[[44.0, 15.0], [44.01, 15.0], [44.01, 15.01], [44.0, 15.0]]],
        },
    }

    def call():
        return client.post("/v1/fields/F-scantest/imagery/backfill", headers=headers, json=req)

    for reason in ("async_disabled", "tenant_not_served", "worker_status_unavailable"):
        if reason == "tenant_not_served":
            monkeypatch.setenv("RASTER_ASYNC_BACKFILL_ENABLED", "true")
            monkeypatch.setenv("RASTER_BACKFILL_TENANTS", str(uuid4()))
        if reason == "worker_status_unavailable":
            monkeypatch.setenv("RASTER_BACKFILL_TENANTS", tenant)
        r = call()
        assert r.status_code == 503 and r.json()["detail"] == policy.refusal(reason), r.text
    req["tenant_id"] = str(uuid4())
    assert call().status_code == 403


@pytest.mark.skipif(not DSN, reason="requires migrated PostgreSQL")
def test_monthly_run_persists_provider_generation_at_insert(monkeypatch):
    import json

    import db_persist as db

    tenant = str(uuid4())
    monkeypatch.setattr(db, "DATABASE_URL", DSN)

    async def check():
        conn = await asyncpg.connect(DSN)
        try:
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            for provider in ("cdse", "element84"):
                wanted = policy.pending_catalog(provider, ["lab", 7])
                run = await db.insert_backfill_run(
                    tenant_id=tenant,
                    field_id="fld-policy",
                    preset="custom",
                    from_date="2026-01-03",
                    to_date="2026-01-20",
                    months=1,
                    indices=["ndvi"],
                    max_cloud_pct=40.0,
                    admission_plan=wanted,
                )
                assert (
                    run
                    and json.loads(
                        await conn.fetchval(
                            "SELECT cdse_scene_plan FROM backfill_runs WHERE id=$1", run
                        )
                    )
                    == wanted
                )
        finally:
            await conn.execute("DELETE FROM backfill_runs WHERE tenant_id=$1", tenant)
            await conn.close()

    asyncio.run(check())
