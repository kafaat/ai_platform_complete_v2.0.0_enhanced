"""One confirmation, one event even after a committed response is lost."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from tests_v9.test_water_source_assignment_journey_live_pg import _run


@pytest.mark.integration
def test_manual_recovery_requires_same_farm_actor_and_payload(monkeypatch):
    async def case(client, db, fields, actor):
        from api.routers import irrigation_engineering as irrigation
        from api.routers import settings

        app = client._transport.app
        app.include_router(irrigation.router)
        app.include_router(settings.router)
        settlement = AsyncMock(return_value=None)
        monkeypatch.setattr(irrigation, "settle_confirmed_manual_execution", settlement)
        monkeypatch.setattr(
            irrigation, "_live_plan_recheck", AsyncMock(return_value={"violations": []})
        )
        field, eid = fields[0], str(uuid4())
        farm = await db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", field)
        # v190 takes an execution only from the registered plan it copies.
        plan = uuid4().hex
        await db.execute(
            """
            INSERT INTO irrigation_manual_execution_sources
            (tenant_id,execution_plan_id,decision_id,review_id,candidate_lineage_id,field_id,season_id,
             system_id,target_depth_mm,target_volume_m3,valid_from,valid_until,water_truth_digest,
             plan_digest,source_payload,created_by)
            SELECT tenant_id,$2,'dec','rev','cand',field_id,'s','sys',1,10,now()-interval '2 hours',
              now()+interval '1 hour',repeat('b',64),$3,'{}','operator' FROM fields WHERE field_id=$1
            """,
            field,
            plan,
            plan * 2,
        )
        await db.execute(
            """
            INSERT INTO irrigation_manual_executions
            (execution_id,tenant_id,field_id,season_id,system_id,recommendation_id,recommendation_digest,
             execution_mode,state,target_depth_mm,target_volume_m3,valid_from,valid_until,idempotency_key,
             created_by,decision_id,execution_plan_id,plan_digest,water_truth_digest)
            SELECT $1,tenant_id,field_id,season_id,system_id,'rec',repeat('a',64),'manual_measured',
              'started',target_depth_mm,target_volume_m3,valid_from,valid_until,$3,'operator',
              decision_id,execution_plan_id,plan_digest,water_truth_digest
              FROM irrigation_manual_execution_sources WHERE execution_plan_id=$2
            """,
            eid,
            plan,
            uuid4().hex,
        )
        path = f"/api/v1/irrigation/engineering/manual-executions/{eid}/confirm"
        now = datetime.now(UTC)
        data = dict(
            recovery_farm_id=farm,
            recovery_field_id=field,
            confirmation=dict(
                started_at=(now - timedelta(hours=1)).isoformat(),
                stopped_at=now.isoformat(),
                completion_ratio=1,
                meter_start_m3=10,
                meter_end_m3=20,
            ),
        )
        headers = {"Idempotency-Key": str(uuid4())}

        async def send(body=data):
            return await client.post(path, json=body, headers=headers)

        assert (await send()).status_code == 403
        save = await client.put(
            "/api/v1/settings",
            json=dict(
                scope="farm",
                farm_id=farm,
                key="links.manual",
                expected_version=0,
                value=dict(value=1, decided_by="operator"),
            ),
        )
        assert save.is_success, save.text
        # Before the first success: afterwards the reused key alone would refuse all three.
        elsewhere = await send({**data, "recovery_field_id": "other"})
        assert elsewhere.status_code == 409
        assert "manual_recovery_scope_missing" in elsewhere.text
        grants = "UPDATE farm_access_grants SET is_active=$2 WHERE farm_id=$1"
        actor[:] = [0, 1, "manager"]
        await db.execute(grants, farm, False)
        elsewhere = await send()
        assert elsewhere.status_code == 403
        assert "manual_recovery_not_authorized" in elsewhere.text
        await db.execute(grants, farm, True)
        actor[:] = [0, 0, "owner"]
        running = await send()
        assert running.status_code == 409
        assert "EXECUTION_MUST_BE_STOPPED_BEFORE_CONFIRMATION" in running.text
        await db.execute(
            "UPDATE irrigation_manual_executions SET state='stopped', stopped_at=now() "
            "WHERE execution_id=$1",
            eid,
        )
        assert settlement.await_count == 0
        first = await send()
        assert first.status_code == 200, first.text
        repeated = await send()
        assert repeated.json() == first.json()
        assert first.json()["execution_id"] == eid and first.json()["as_applied_digest"]
        assert (await send({**data, "recovery_farm_id": "other"})).status_code == 403
        assert (
            await send({**data, "confirmation": {**data["confirmation"], "meter_start_m3": 11}})
        ).status_code == 409
        actor[:] = [0, 1, "manager"]
        assert (await send()).status_code == 409
        assert settlement.await_count == 1
        assert (
            await db.fetchval(
                "SELECT count(*) FROM irrigation_manual_execution_events WHERE execution_id=$1", eid
            )
            == 1
        )

    _run(case)
