"""One season through issuance, acceptance, early closure, two harvest lots and late review.

Real ASGI routes and PostgreSQL writes. A synthetic authenticated user, the trusted
observation feed, two independent peer outcomes, the application harvest clock and
external owner reads are fixtures. There is no inference of causal benefit.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from live_connection import LiveConnection


@pytest.mark.integration
@pytest.mark.security
def test_two_lots_after_close_revise_one_accepted_forecast(monkeypatch, tmp_path):
    _exercise(monkeypatch, tmp_path, adopt=False)


@pytest.mark.integration
@pytest.mark.security
def test_late_harvest_with_an_unassigned_lot_revises_the_same_forecast(monkeypatch, tmp_path):
    _exercise(monkeypatch, tmp_path, adopt=True)


def _exercise(monkeypatch, tmp_path, *, adopt):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated disposable PostgreSQL")
    asyncpg = pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    monkeypatch.setenv("SAHOOL_TENANT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    asyncio.run(_scenario(asyncpg, monkeypatch, adopt))


async def _scenario(asyncpg, monkeypatch, adopt):
    db = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    tx = db.transaction()
    await tx.start()
    try:
        if await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"cycle_{uuid4().hex}"
            await db.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'SET LOCAL ROLE "{role}"'
            )
        assert not await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
        await _cycle(db, monkeypatch, adopt)
    finally:
        await tx.rollback()
        await db.close()


async def _cycle(db, monkeypatch, adopt):
    import validate_observations as vo
    from api import farm_ledger_amounts, platform_runtime
    from api import harvest_models as harvest
    from api.harvest_models import read_harvest_context
    from api.learning_feedback import (
        list_pending_learning_proposals,
        process_pending_season_refresh,
        process_season_closed_event,
    )
    from api.routers import field_ai_context as advisor
    from api.routers import fields, learning
    from api.routers import harvest_traceability as lots
    from api.routers import recommendations as rec
    from core.canonical_schemas import UserRole, UserSchema
    from core.engines import harvest_traceability as custody
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    tenant = str(uuid4())
    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    field, farm, season = (uuid4().hex for _ in range(3))
    today = datetime.now(UTC).date()
    await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
    await db.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'current')", farm, tenant
    )
    await db.execute(
        """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
                    VALUES ($1,$2::uuid,$3,'field',2,'wheat')""",
        field,
        tenant,
        farm,
    )

    app = FastAPI()
    # The routes open their own tenant transactions on this one real connection.
    monkeypatch.setattr(platform_runtime, "_DB_POOL", LiveConnection(db))
    monkeypatch.setattr(
        rec, "_mirror_recommendation_outcome_to_service", AsyncMock(return_value={})
    )
    monkeypatch.setattr(advisor, "_owner_reads", AsyncMock(return_value=({}, {}, {}, {})))
    app.dependency_overrides[platform_runtime.get_current_user] = lambda: actor
    for module in (rec, fields, lots, advisor, learning):
        app.include_router(module.router)

    async def sow(sid, day, status):
        await db.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
                         VALUES($1,$2::uuid,$3,'["wheat"]',$4,$5)""",
            sid,
            tenant,
            field,
            day,
            status,
        )

    def path(sid):
        return f"/api/v1/fields/{field}/seasons/{sid}/harvest-reconciliation"

    recs = "/api/v1/recommendations"
    batches = "/api/v1/harvest-lots"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def submit(url, body):
            response = await client.post(url, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        async def twice(url, body):
            headers = {"Idempotency-Key": str(uuid4())}
            first = await client.post(url, json=body, headers=headers)
            assert first.status_code == 201, first.text
            repeated = await client.post(url, json=body, headers=headers)
            assert repeated.status_code == 201 and repeated.json() == first.json(), repeated.text
            return first.json()

        async def weigh(sid, kg, day):
            lot = await twice(
                batches,
                dict(
                    field_id=field,
                    season_id=sid,
                    crop="wheat" if sid else None,
                    harvest_date=day.isoformat(),
                    quantity_kg=kg,
                ),
            )
            lid = lot["harvest_lot_id"]
            await twice(
                f"{batches}/{lid}/custody-events",
                dict(event_type="harvest", quantity_kg=kg, occurred_at=f"{day}T08:00:00Z"),
            )
            return lid

        await sow(season, today - timedelta(days=5), "active")
        request = {
            "field_id": field,
            "crop": "wheat",
            "current_indicators": {"predicted_yield_t_ha": 99},
        }
        initial = await submit(recs + "/for-field", request)
        assert initial["recommendation"]["predicted_yield_t_ha"] is None
        assert initial["recommendation"]["status"] == "blocked"
        tap = {"field_id": field, "crop": "wheat", "accepted": True}
        refused = await client.post(
            recs + "/outcomes", json={**tap, "recommendation_id": initial["rec_id"]}
        )
        assert refused.status_code == 422
        assert "محجوبة" in refused.json()["detail"]
        sources = []
        for i, kg in enumerate((4600, 9000, 8000), 1):
            sid = uuid4().hex
            day = today - timedelta(days=365 * i)
            await sow(sid, day - timedelta(days=150), "closed")
            lid = await weigh(sid, kg, day)
            history = await submit(path(sid), dict(lot_ids=[lid], harvested_area_ha=2))
            sources.append(history["harvest_digest"])

        # Keep the actual validator and quality gate; only the observable provider is simulated.
        with monkeypatch.context() as provider:
            provider.setattr(
                vo, "available_observables", lambda _: {item["id"] for item in vo.load_matrix()}
            )
            good = await submit(recs + "/for-field", request)
        assert good["delivered"] and good["persisted"] and good["season_id"] == season
        rid = good["rec_id"]
        forecast = good["recommendation"]
        assert forecast["status"] == "issued" and forecast["predicted_yield_t_ha"] == 4.0, forecast
        detail = (await client.get(f"{recs}/{rid}")).json()
        lineage = detail["explanation"]["provenance"]["yield_forecast"]
        assert [x["harvest_digest"] for x in lineage["history"]] == sources
        pending = await twice(recs + "/outcomes", {**tap, "recommendation_id": rid})
        assert pending["authoritative_store"] == "sahool-platform"

        async def observed():
            records = await db.fetch(
                "SELECT * FROM recommendation_outcomes WHERE recommendation_id=$1", rid
            )
            assert len(records) == 1 and records[0]["outcome_id"] == pending["outcome_id"]
            assert records[0]["season_id"] == season and records[0]["accepted"]
            return records[0]

        assert (await observed())["actual_yield_t_ha"] is None

        for _ in range(2):
            await db.execute(
                """INSERT INTO recommendation_outcomes
               (tenant_id,field_id,farm_id,season_id,crop,recommendation_id,
                predicted_yield_t_ha,actual_yield_t_ha,accepted,matured_within_lag)
               VALUES($1,$2,$3,$4,'wheat',$5,4,4.2,true,true)""",
                tenant,
                *(uuid4().hex for _ in range(4)),
            )
        close = await client.patch(
            f"/api/v1/fields/{field}/seasons/{season}", json={"status": "closed"}
        )
        assert close.status_code == 200, close.text
        events = await db.fetch(
            """SELECT e.event_id,o.aggregate_key FROM events e JOIN event_outbox o USING (event_id)
          WHERE e.event_type='season.closed' AND e.entity_id=$1 AND e.tenant_id=$2""",
            season,
            tenant,
        )
        assert len(events) == 1 and events[0]["aggregate_key"] == f"{tenant}:season:{season}"

        async def consume():
            return await process_season_closed_event(
                db,
                event_id=str(events[0]["event_id"]),
                tenant_id=tenant,
                field_id=field,
                season_id=season,
            )

        blocked = await consume()
        assert blocked["status"] == "blocked" and blocked["evaluation"]["independent_units"] == 0

        class AtHarvest(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=125)

        for module in (harvest, custody, farm_ledger_amounts):
            monkeypatch.setattr(module, "datetime", AtHarvest)
        day = today + timedelta(days=120)
        lids = [await weigh(season, 3400, day), await weigh(None if adopt else season, 5000, day)]
        sale = await twice(
            f"{batches}/{lids[0]}/custody-events",
            dict(event_type="sales", quantity_kg=100, occurred_at=f"{day}T11:00:00Z"),
        )
        await db.execute(
            """INSERT INTO farm_operation_ledger(operation_id,tenant_id,season_id,farm_id,
         field_id,operation_type,operation_date,cost_amount,currency)
         VALUES($1,$2::uuid,$3,$4,$5,'harvest',$6,300,'YER')""",
            uuid4().hex,
            tenant,
            season,
            farm,
            field,
            day,
        )
        eid = sale["custody_event_id"]
        body = dict(
            lot_ids=lids,
            harvested_area_ha="2",
            sales=[
                dict(custody_event_id=eid, receipt_line="sale-1", unit_price="12", currency="YER")
            ],
        )
        if adopt:
            preview = (
                await client.get(
                    batches, params=dict(field_id=field, season_id=season, review="true")
                )
            ).json()
            (candidate_lot,) = preview["unassigned_lots"]
            assert candidate_lot["harvest_lot_id"] == lids[1]
            assert candidate_lot["crop"] is None and candidate_lot["weighed"]
            request = dict(
                lot_ids=lids, harvested_area_ha="2", adoption_digest=preview["adoption_digest"]
            )
            sealed = await submit(path(season), request)
            assert sealed["adopted_lot_ids"] == [lids[1]]
            assert sealed["outcomes"]["recorded"] == 1 and not sealed["posted_sales"]
        first = await submit(path(season), body)
        repeat = await submit(path(season), body)
        assert first["posted_sales"] == [eid] and repeat["replayed"] and not repeat["posted_sales"]
        if adopt:
            assert first["harvest_digest"] == sealed["harvest_digest"]
            assert first["outcomes"]["replayed"] == 1
        else:
            assert first["outcomes"]["recorded"] == 1
        assert repeat["outcomes"]["replayed"] == 1
        assert first["harvest_digest"] == repeat["harvest_digest"]
        assert first["sold_quantity_kg"] == 100 and first["quantity_kg"] == 8400
        assert first["actual_yield_kg_ha"] == 4200 and first["actual_yield_t_ha"] == 4.2
        report = first["economics"]
        assert (
            report["revenue"] == 1200
            and report["total_cost"] == 300
            and report["gross_margin"] == 900
        ), report
        asked = {"field_id": field, "season_id": season, "review": "true"}
        review = (await client.get(batches, params=asked)).json()
        assert len(review["lots"]) == 2 and all(x["status"] != "sold" for x in review["lots"])
        assert len(review["sales"]) == 1 and review["sales"][0]["status"] == "posted"
        assert (
            await db.fetchval(
                "SELECT count(*) FROM farm_revenue_records WHERE season_id=$1", season
            )
            == 1
        )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harvest_outcome_links WHERE recommendation_id=$1", rid
            )
            == 1
        )
        row = await observed()
        assert row["predicted_yield_t_ha"] == 4 and row["actual_yield_t_ha"] == Decimal("4.2")
        assert row["matured_within_lag"]
        assert (await consume())["evaluation"] == blocked["evaluation"]
        ready = await process_pending_season_refresh(db, tenant_id=tenant)
        assert ready["status"] == "review_ready" and ready["evaluation"]["independent_units"] == 3
        assert ready["evaluation"]["mae_t_ha"] == 0.2
        assert not ready["promotion_candidate"]["auto_promote"]
        proposals = await list_pending_learning_proposals(db, kind="model_promotion", limit=10)
        assert (
            len(proposals) == 1
            and proposals[0]["proposal_id"] == ready["promotion_candidate"]["candidate_id"]
        )
        assert await process_pending_season_refresh(db, tenant_id=tenant) is None
        # Record a review of this exact pool without promoting anything.
        target = proposals[0]["proposal_id"]
        url = f"/api/v1/learning/governed-proposals/model_promotion/{target}/review"
        accept = {
            "decision": "accept",
            "reason": "reviewed synthetic harvest evidence",
            "reviewed_pool_digest": ready["evaluation"]["pool_digest"],
        }
        owner = actor
        actor = UserSchema(str(uuid4()), tenant, UserRole.MANAGER, "manager")
        assert (await client.post(url, json=accept)).status_code == 403
        actor = owner
        unrelated = {**accept, "reviewed_pool_digest": "0" * 64}
        assert (await client.post(url, json=unrelated)).status_code == 409
        reviewed = await submit(url, accept)
        assert reviewed["reviewed_by"] == str(actor.user_id)
        assert reviewed["status"] == "approved" and reviewed["auto_promote"] is False
        assert reviewed["applied"] is False and not reviewed["idempotent_replay"]
        assert (await submit(url, accept))["idempotent_replay"]
        assert (
            await db.fetchval(
                """SELECT count(*) FROM events e JOIN event_outbox o USING (event_id)
             WHERE e.tenant_id=$1 AND e.event_type='learning.proposal.review_recorded'
             AND e.payload->>'proposal_id'=$2""",
                tenant,
                target,
            )
            == 1
        )
        assert await list_pending_learning_proposals(db, kind="model_promotion", limit=10) == []
        measure, money = await read_harvest_context(db, actor, field, with_economics=True)
        assert money["gross_margin"] == 900 and measure["harvest_digest"] == first["harvest_digest"]
        packet = await client.get(f"/api/v1/fields/{field}/ai-context-pack")
        assert packet.status_code == 200, packet.text
        assert packet.json()["last_verified_harvest"] == measure
        print(
            "CYCLE",
            json.dumps(
                dict(
                    adopted_lot=adopt,
                    history=3,
                    forecast_t_ha=4,
                    actual_t_ha=4.2,
                    field=field,
                    season=season,
                    recommendation=rid,
                    harvest_digest=measure["harvest_digest"],
                    evaluation=ready["status"],
                    mae=ready["evaluation"]["mae_t_ha"],
                    recorded_margin_yer=900,
                    advisor_harvest_match=True,
                    reviewer_result=reviewed["status"],
                    auto_promote=reviewed["auto_promote"],
                    applied=reviewed["applied"],
                )
            ),
        )
