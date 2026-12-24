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
    from fastapi import FastAPI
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
            VALUES($1,$2,$3::uuid,'["wheat"]',$4,$5,'closed')""",
            season,
            field,
            tenant,
            day - timedelta(days=140),
            day,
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
            sale = await twice(
                custody, dict(event_type="sales", quantity_kg=100, occurred_at=f"{day}T10:00:00Z")
            )
            eid = sale["custody_event_id"]
            view = await review()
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
