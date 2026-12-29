"""Opt-in live HTTP + PG on a private, freshly initialized loopback test cluster.

Only the authenticated identity is substituted. Mount the actual operation router;
exercise its permissions, tenant transaction, inventory owner and migrated tables.
The test refuses an existing application database. See docs/nursery.md.
"""

import asyncio
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "migrations"
TENANT = str(uuid4())
OTHER = str(uuid4())
pytestmark = pytest.mark.integration


async def _prepare(db):
    # Minimal prerequisites of the real v19, v22, v32, v35 and v319 definitions.
    await db.execute("""
        CREATE TABLE fields (field_id varchar(50) PRIMARY KEY, tenant_id uuid NOT NULL);
        CREATE FUNCTION update_updated_at_column() RETURNS trigger LANGUAGE plpgsql
          AS $$ BEGIN NEW.updated_at = now(); RETURN NEW; END $$;
    """)
    for name in (
        "v10_command_store_lifecycle",
        "v9_rls_tenant_isolation",
        "v19_farms",
        "v22_inventory",
        "v32_seasons",
        "v35_activities",
        "v122_rls_with_check_session_unification",
        "v319_activity_lifecycle",
        "v351_nursery_events",
        "v351_nursery_events.down",
        "v351_nursery_events",
        "v351_nursery_events",
        "v206_rls_final_hardening",
    ):
        await db.execute((SQL / f"{name}.sql").read_text(encoding="utf-8"))
    await db.execute("""
        CREATE ROLE nursery_test_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS;
        GRANT USAGE ON SCHEMA public TO nursery_test_runtime;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nursery_test_runtime;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nursery_test_runtime;
    """)
    for i, tenant in enumerate((TENANT, OTHER), 1):
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,'test')", f"farm{i}", tenant
        )
        await db.execute(
            "INSERT INTO inventory_items(item_id,tenant_id,name,category) VALUES($1,$2,'tomato','seed')",
            f"item{i}",
            tenant,
        )
        await db.execute(
            """INSERT INTO inventory_batches(batch_id,tenant_id,item_id,quantity,unit,batch_code,supplier,expiry_date)
                         VALUES($1,$2,$3,2000,'unit','lot','supplier',current_date+90)""",
            "bat-seed" if i == 1 else "foreign",
            tenant,
            f"item{i}",
        )
    for i, qty in enumerate((440, 340), 1):
        await db.execute("INSERT INTO fields VALUES ($1,$2,'farm1')", f"f{i}", TENANT)
        await db.execute(
            "INSERT INTO seasons(season_id,field_id,tenant_id) VALUES ($1,$2,$3)",
            f"s{i}",
            f"f{i}",
            TENANT,
        )
        await db.execute(
            """INSERT INTO activities(activity_id,tenant_id,field_id,season_id,activity_type,details,performed_on,status)
                          VALUES ($1,$2,$3,$4,'planting',$5::jsonb,current_date,'done')""",
            f"act{i}",
            TENANT,
            f"f{i}",
            f"s{i}",
            json.dumps(dict(unit="seedlings", quantity=qty, nursery_batch_id="B1")),
        )


async def _certificate_checks(client, db, sow):
    from nursery_journey import ROUTE

    await db.execute("INSERT INTO farms(farm_id,tenant_id,name) VALUES('farm3',$1,'third')", TENANT)
    await db.execute(
        """INSERT INTO inventory_batches(batch_id,tenant_id,item_id,quantity,unit,batch_code,supplier,expiry_date)
           VALUES('second-lot',$1,'item1',200,'unit','lot-2','supplier',current_date+90)""",
        TENANT,
    )

    async def submit(**changes):
        return await client.post(
            ROUTE,
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "farm_id": "farm3",
                "nursery_batch_id": "another",
                "kind": "sow",
                "expected_revision": 0,
                "body": {**sow, "quantity": 10, "evidence_ref": "new-sowing", **changes},
            },
        )

    for change in (
        {"crop_id": "wheat"},
        {"variety_id": "other"},
        {"purity_pct": 96},
        {"germination_pct": 80},
        {"certificate_expiry": (datetime.now(UTC).date() + timedelta(days=40)).isoformat()},
        {"inventory_batch_id": "second-lot"},
        {"certificate_ref": "cert-C", "variety_id": "other"},
    ):
        result = await submit(**change)
        assert result.status_code == 409, (change, result.text)
        assert result.json()["detail"] == "seed_certificate_conflict"
    await db.execute("UPDATE inventory_batches SET supplier='changed' WHERE batch_id='bat-seed'")
    assert (await submit()).status_code == 409
    await db.execute("UPDATE inventory_batches SET supplier='supplier' WHERE batch_id='bat-seed'")
    assert await db.fetchval("SELECT count(*) FROM nursery_events WHERE farm_id='farm3'") == 0
    assert (
        await db.fetchval("SELECT quantity FROM inventory_batches WHERE batch_id='bat-seed'") == 900
    )
    assert (
        await db.fetchval("SELECT quantity FROM inventory_batches WHERE batch_id='second-lot'")
        == 200
    )
    # A new quantity, batch, farm and sowing receipt may reuse unchanged certification.
    assert (await submit()).status_code == 201
    assert (
        await db.fetchval("SELECT quantity FROM inventory_batches WHERE batch_id='bat-seed'") == 890
    )


async def _checks(client, db, monkeypatch):
    from nursery_journey import ROUTE, SCOPE, journey
    from test_nursery_measurements import ready_commands

    assert (await client.get(ROUTE, params=SCOPE)).status_code == 404
    monkeypatch.setenv("FEATURE_NURSERY", "1")
    final = await journey(client)
    assert final["advice"]["status"] == "evidence_only", final["advice"]
    assert final["state"]["measurements"]["ec"]["corrected_ec"] == 1.1
    assert (
        await db.fetchval("SELECT quantity FROM inventory_batches WHERE batch_id='bat-seed'")
        == 1000
    )
    assert await db.fetchval("SELECT count(*) FROM nursery_events") == final["revision"]
    print(
        "J05-C02",
        json.dumps(
            {
                "revision": final["revision"],
                "metrics": final["metrics"],
                "established": final["state"]["established"],
                "advice": final["advice"]["status"],
            },
            sort_keys=True,
        ),
    )
    for actor, code in (("other", 404), ("excluded", 403), ("reader", 200)):
        response = await client.get(ROUTE, params=SCOPE, headers={"X-Actor": actor})
        assert response.status_code == code, response.text
        if actor == "reader":
            result = response.json()
            assert "metrics" not in result and "economics" not in result["state"]
            assert "economics" not in result["advice"]["facts"]

    revisions = {"B1": final["revision"]}

    async def command(batch, kind, body, actor="operator", status=201, key=None):
        data = {
            **SCOPE,
            "nursery_batch_id": batch,
            "kind": kind,
            "body": body,
            "expected_revision": revisions.get(batch, 0),
        }
        headers = {"X-Actor": actor, "Idempotency-Key": str(key or uuid4())}
        response = await client.post(ROUTE, json=data, headers=headers)
        assert response.status_code == status, (kind, response.text)
        if status == 201:
            revisions[batch] = response.json()["revision"]

    sow = dict(
        inventory_batch_id="bat-seed",
        quantity=100,
        crop_id="tomato",
        variety_id="fixture",
        purity_pct=99,
        germination_pct=90,
        certificate_ref="cert-B",
        certificate_expiry=(datetime.now(UTC).date() + timedelta(days=30)).isoformat(),
        evidence_ref="seed-B",
    )
    await command("B2", "sow", sow, "reader", 403)
    await command("B2", "sow", dict(sow, inventory_batch_id="foreign"), status=409)
    await command("B2", "sow", dict(sow, germination_pct=101), status=422)
    monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_DEDUCTION", "0")
    await command("B2", "sow", sow, status=409)
    monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_DEDUCTION", "1")
    key = uuid4()
    await command("B2", "sow", sow, key=key)
    await _certificate_checks(client, db, sow)
    await command("B3", "sow", sow, status=409, key=key)
    classic = await client.post(
        ROUTE,
        headers={"Idempotency-Key": str(key)},
        json={
            "operation_date": datetime.now(UTC).date().isoformat(),
            "operation_type": "planting",
            "farm_id": "farm1",
            "inputs": [
                {
                    "input_type": "seed",
                    "inventory_batch_id": "bat-seed",
                    "inventory_item_id": "item1",
                    "quantity": 100,
                    "unit": "unit",
                }
            ],
        },
    )
    assert classic.status_code == 409, classic.text
    await command("B3", "sow", sow)
    await command("B3", "germinate", dict(quantity=100, uniform=100, evidence_ref="g3"))
    loss = dict(reason="damage", quantity=5, evidence_ref="loss-B3")
    await command("B3", "loss", loss)
    await command("B3", "loss", loss, status=409)
    cost = dict(
        source_ref="charge1",
        pool_ref="invoice",
        pool_amount="100",
        amount="50",
        category="media",
        currency="YER",
    )
    await command("B2", "cost", cost)
    await command("B3", "cost", cost, status=409)
    await command("B3", "cost", dict(cost, source_ref="charge2", amount="80"), status=409)
    await command("B3", "cost", dict(cost, source_ref="charge2"))
    await command("B2", "germinate", dict(quantity=100, uniform=100, evidence_ref="gb"))
    await command("B2", "tray_use", dict(tray_id="tray1", max_uses=3), status=409)
    await command(
        "B1", "tray_return", dict(tray_id="tray1", condition="intact", evidence_ref="return")
    )
    await command("B2", "tray_use", dict(tray_id="tray1", max_uses=3), status=409)
    await command(
        "B1", "tray_sanitize", dict(tray_id="tray1", method="steam", evidence_ref="sanitize")
    )
    for kind, body, actor in ready_commands(lambda: datetime.now(UTC)):
        await command("B2", kind, body, actor)

    async def get(batch):
        response = await client.get(ROUTE, params={**SCOPE, "nursery_batch_id": batch})
        assert response.status_code == 200, response.text
        return response.json()

    assert (await get("B2"))["unallocated_expenses"] == {"invoice": "0"}
    assert (await get("B2"))["state"]["trays"]["tray1"]["uses"] == 2
    await command("B2", "release", dict(evidence_ref="qc-B", quantity=100), "reviewer")

    async def net(batch, action):
        await command(
            batch, "maintenance", dict(task="net", action=action, evidence_ref=f"net-{action}")
        )

    await net("B3", "damage")
    dispatch = dict(quantity=60, shipment_id="C", vehicle_ref="truck", evidence_ref="pack")
    assert "farm_damage" in (await get("B2"))["gaps"]
    await command("B2", "dispatch", dispatch, status=409)
    await net("B3", "repair")
    await net("B3", "complete")
    await command("B2", "dispatch", dispatch, status=409)
    await net("B2", "complete")
    await command("B2", "dispatch", dispatch, status=409)
    await command("B2", "release", dict(evidence_ref="qc-C", quantity=100), "reviewer")
    await command("B2", "dispatch", dispatch)
    await command("B2", "receive", dict(shipment_id="C", quantity=60, evidence_ref="rcpt"))
    await command(
        "B3",
        "withdraw_seed_certificate",
        dict(certificate_ref="cert-B", reason="withdrawn", evidence_ref="notice"),
        "reviewer",
    )
    await command("B2", "dispatch", dict(dispatch, quantity=10, shipment_id="D"), status=409)
    await command(
        "B2", "sale", dict(source_ref="S", unit_price="1", currency="YER", quantity=60), status=409
    )
    await command(
        "B2",
        "revoke_calibration",
        dict(certificate_id="cert-ec", evidence_ref="retired"),
        "reviewer",
    )
    assert "ec_certificate_invalid" in (await get("B2"))["gaps"]
    assert (await get("B2"))["advice"]["status"] == "abstain"
    assert (
        await db.fetchval("SELECT quantity FROM inventory_batches WHERE batch_id='bat-seed'") == 790
    )
    assert (
        await db.fetchval("SELECT quantity FROM inventory_batches WHERE batch_id='foreign'") == 2000
    )
    assert await db.fetchval("SELECT count(*) FROM nursery_events") == sum(revisions.values()) + 1
    await db.execute("UPDATE activities SET version=version+1 WHERE activity_id='act1'")
    assert (await client.get(ROUTE, params=SCOPE)).status_code == 409


async def _exercise(monkeypatch, options):
    import asyncpg
    import httpx
    import uvicorn
    from api import platform_runtime as runtime
    from api.routers import farm_operations_ledger
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI, Header

    db = await asyncpg.connect(**options)
    try:
        assert not await db.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_tables WHERE schemaname='public')"
        )
        await _prepare(db)
        print("PostgreSQL", await db.fetchval("SHOW server_version"))

        async def setup(conn):
            await conn.execute("SET ROLE nursery_test_runtime")

        async with asyncpg.create_pool(**options, min_size=1, max_size=5, setup=setup) as pool:
            monkeypatch.setattr(runtime, "_DB_POOL", pool)
            monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "1")
            monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_DEDUCTION", "1")
            monkeypatch.delenv("FEATURE_NURSERY", raising=False)
            monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

            app = FastAPI()

            async def identity(x_actor: str = Header("operator")):
                reader = x_actor in {"reader", "excluded"}
                return UserSchema(
                    user_id=x_actor,
                    tenant_id=OTHER if x_actor == "other" else TENANT,
                    role=UserRole.AGRONOMIST if reader else UserRole.OWNER,
                    name_ar="اختبار",
                    farm_scope_loaded=reader,
                    farm_ids_access=["farm1"] if x_actor == "reader" else [],
                )

            app.dependency_overrides[runtime.get_current_user] = identity
            app.include_router(farm_operations_ledger.router)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                server = uvicorn.Server(
                    uvicorn.Config(app, log_level="error", lifespan="off", ws="none")
                )
                worker = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    async with asyncio.timeout(10):
                        while not server.started:
                            if worker.done():
                                await worker
                            await asyncio.sleep(0.01)
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{port}", trust_env=False
                    ) as client:
                        await _checks(client, db, monkeypatch)
                finally:
                    server.should_exit = True
                    await worker
            async with pool.acquire() as conn:
                assert not await conn.fetchval("SELECT count(*) FROM nursery_events")
                async with conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", OTHER)
                    assert not await conn.fetchval("SELECT count(*) FROM nursery_events")
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
                    assert await conn.fetchval("SELECT count(*) FROM nursery_events") > 0
        for sql in (
            "UPDATE nursery_events SET kind='x'",
            "DELETE FROM nursery_events",
            "TRUNCATE nursery_events",
        ):
            with pytest.raises(asyncpg.RaiseError, match="nursery_events_append_only"):
                await db.execute(sql)
        with pytest.raises(asyncpg.RaiseError, match="Rollback would discard"):
            await db.execute((SQL / "v351_nursery_events.down.sql").read_text(encoding="utf-8"))
        await db.execute("ROLLBACK")
        assert await db.fetchval("SELECT count(*) FROM nursery_events") > 0
    finally:
        await db.close()


@pytest.mark.skipif(
    not os.getenv("NURSERY_TEST_PORT"), reason="requires isolated PostgreSQL cluster"
)
def test_nursery_http_postgres(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))
    monkeypatch.syspath_prepend(str(ROOT / "tests_v9"))
    options = dict(
        host="127.0.0.1",
        port=int(os.environ["NURSERY_TEST_PORT"]),
        database="nursery_disposable",
        user="postgres",
        password=os.getenv("NURSERY_TEST_PASSWORD"),
    )
    asyncio.run(_exercise(monkeypatch, options))
