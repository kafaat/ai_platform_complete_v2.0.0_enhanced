"""Client wire contract against the real harvest router, command store and ledger."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_weigh_sell_reconcile_and_reverse_over_http(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated disposable PostgreSQL")
    asyncpg = pytest.importorskip("asyncpg")
    from api import harvest_models as hr
    from api.routers import harvest_traceability as router
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI, HTTPException
    from httpx import ASGITransport, AsyncClient

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    db = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    tx = db.transaction()
    await tx.start()
    try:
        if await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"harvest_{uuid4().hex}"
            await db.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'SET LOCAL ROLE "{role}"'
            )
        field, farm, season = (uuid4().hex for _ in range(3))
        tenant = str(uuid4())
        actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
        day = datetime.now(UTC).date() - timedelta(days=5)
        await db.fetchval("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'farm')", farm, tenant
        )
        await db.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,area_ha,name)
            VALUES($1,$2::uuid,$3,2,'field')""",
            field,
            tenant,
            farm,
        )
        await db.execute(
            """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,season_end,status)
            VALUES($1,$2,$3::uuid,'["wheat"]',$4,$5,'active')""",
            season,
            field,
            tenant,
            day - timedelta(days=140),
            None,
        )

        @asynccontextmanager
        async def connection(user):
            async with db.transaction():
                yield db

        monkeypatch.setattr(router, "tenant_connection", connection)
        monkeypatch.setattr(router, "get_pool", lambda: None)
        for module in (hr, router):
            monkeypatch.setattr(module, "_emit_domain_event", AsyncMock())

        app = FastAPI()
        app.include_router(router.router)
        for route in router.router.routes:
            for dep in route.dependant.dependencies:
                if dep.name in ("user", "_field_actor", "_outcome_actor", "_analytics_actor"):
                    app.dependency_overrides[dep.call] = lambda: actor
        path = f"/api/v1/fields/{field}/seasons/{season}/harvest-reconciliation"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def review():
                response = await client.get(
                    "/api/v1/harvest-lots",
                    params={"field_id": field, "season_id": season, "review": "true"},
                )
                assert response.status_code == 200, response.text
                return response.json()

            async def twice(url, body):
                headers = {"Idempotency-Key": str(uuid4())}
                first = await client.post(url, headers=headers, json=body)
                assert first.status_code == 201, first.text
                repeat = await client.post(url, headers=headers, json=body)
                assert repeat.status_code == 201 and repeat.json() == first.json()
                return first.json()

            before = await review()
            assert before["lots"] == [] and before["area_ha"] == 2 and before["ledger_enabled"]
            payload = dict(
                field_id=field,
                season_id=season,
                crop="wheat",
                harvest_date=day.isoformat(),
                quantity_kg=8400,
            )
            lot = await twice("/api/v1/harvest-lots", payload)
            assert all(lot[k] == v for k, v in payload.items())
            assert not (await review())["lots"][0]["weighed"]
            lid = lot["harvest_lot_id"]
            custody = f"/api/v1/harvest-lots/{lid}/custody-events"
            weigh = dict(event_type="harvest", quantity_kg=8400, occurred_at=f"{day}T08:00:00Z")
            assert (await client.post(custody, json={**weigh, "quantity_kg": 1})).status_code == 422
            await twice(custody, weigh)
            duplicate = await client.post(
                custody, json={**weigh, "occurred_at": f"{day}T08:01:00Z"}
            )
            assert duplicate.status_code == 409
            # A listing is a reservation, not authority to sell beyond its weight.
            listing = await db.fetchval(
                """INSERT INTO market_sales_listings
                   (tenant_id, crop_type, quantity_kg, price_per_kg_usd, status, harvest_lot_id)
                   VALUES ($1::uuid, 'wheat', 80, 1, 'active', $2) RETURNING listing_id""",
                tenant,
                lid,
            )
            oversized = dict(
                event_type="sales",
                quantity_kg=81,
                occurred_at=f"{day}T09:00:00Z",
                event_details={"listing_id": str(listing)},
            )
            refused = await client.post(custody, json=oversized)
            assert (
                refused.status_code == 409
                and refused.json()["detail"] == "listing_sale_quantity_conflict"
            )
            assert not (await review())["sales"]
            assert (
                await db.fetchval(
                    "SELECT quantity_kg FROM market_sales_listings WHERE listing_id=$1", listing
                )
                == 80
            )
            sale = await twice(
                custody, dict(event_type="sales", quantity_kg=100, occurred_at=f"{day}T10:00:00Z")
            )
            eid = sale["custody_event_id"]
            view = await review()
            assert view["lots"][0]["status"] == "harvested"
            assert view["lots"][0]["weighed"] and view["lots"][0]["quantity_kg"] == 8400
            assert (
                view["sales"][0]["status"] == "unpriced"
                and view["sales"][0]["custody_event_id"] == eid
            )
            seal = dict(lot_ids=[lid], harvested_area_ha="2")
            entry = dict(
                custody_event_id=eid, receipt_line="sale-1", unit_price="12", currency="YER"
            )
            confirm = {**seal, "sales": [entry]}
            manager = UserSchema(str(uuid4()), tenant, UserRole.MANAGER, "manager")
            manager.farm_scope_loaded = True
            manager.farm_ids_access = ["different"]
            with pytest.raises(HTTPException) as denial:
                await hr.reconcile_harvest(
                    db,
                    user=manager,
                    field_id=field,
                    season_id=season,
                    req=hr.HarvestReconciliationRequest(**confirm),
                )
            assert (
                denial.value.status_code == 403
                and denial.value.detail == "harvest_farm_not_authorized"
            )
            assert not (await review())["sealed"]
            response = await client.post(path, json=confirm)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["posted_sales"] == [eid] and result["actual_yield_t_ha"] == 4.2
            assert result["harvested_area_ha"] == 2 and result["quantity_kg"] == 8400
            assert (await client.post(path, json=confirm)).json()["replayed"]
            assert (await review())["sales"][0]["status"] == "posted"
            assert (
                await db.fetchval(
                    "SELECT sum(amount) FROM farm_revenue_records WHERE season_id=$1", season
                )
                == 1200
            )
            from api.harvest_models import read_harvest_context
            from api.season_lifecycle import SUPERSEDE_ACTIVE_SEASON_SQL

            # A grant for another farm must never expose the sealed figures.
            hidden, money = await read_harvest_context(db, manager, field, with_economics=True)
            assert not hidden["available"] and not money["available"] and "sales" not in money
            visible, own = await read_harvest_context(db, actor, field, with_economics=True)
            assert visible["available"] and own.get("sales") == 1, own
            # The three invariants must also hold when the application is bypassed.
            for sql, target, reason in [
                (
                    "UPDATE seasons SET actual_yield_kg_ha=actual_yield_kg_ha+1 WHERE season_id=$1",
                    season,
                    "harvest_seal_immutable",
                ),
                (
                    "UPDATE harvest_lots SET crop='barley' WHERE harvest_lot_id=$1",
                    lid,
                    "harvest_seal_immutable",
                ),
                (
                    "UPDATE farm_revenue_records SET amount=999 WHERE season_id=$1",
                    season,
                    "harvest_revenue_immutable",
                ),
            ]:
                with pytest.raises(asyncpg.PostgresError, match=reason) as guarded:
                    async with db.transaction():
                        await db.execute(sql, target)
                assert guarded.value.sqlstate == "55000"
            for offset in (-1, 0, 1, 6):
                nested = db.transaction()
                await nested.start()
                try:
                    closed = await db.fetchrow(
                        SUPERSEDE_ACTIVE_SEASON_SQL, field, "active", day + timedelta(days=offset)
                    )
                    assert closed["season_end"] == day + timedelta(days=max(0, offset - 1))
                finally:
                    await nested.rollback()
            reversal = {
                **seal,
                "reversals": [
                    dict(custody_event_id=eid, receipt_line="cancel-1", reason="wrong invoice")
                ],
            }
            assert (await client.post(path, json=reversal)).json()["reversed_sales"] == [eid]
            assert (await review())["sales"][0]["status"] == "reversed"
            assert (
                await db.fetchval(
                    "SELECT sum(amount) FROM farm_revenue_records WHERE season_id=$1", season
                )
                == 0
            )
    finally:
        await tx.rollback()
        await db.close()
