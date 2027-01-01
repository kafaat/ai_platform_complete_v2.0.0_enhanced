"""v348. Exercise field measurements through both platform routes under real RLS.

All records, including journal entries, disappear with the outer transaction. Use
TEST_DATABASE_URL pointing to a migrated PostgreSQL database with PostGIS.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.security]


@asynccontextmanager
async def scenario(monkeypatch, *, connection=rolled_back_connection):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api import platform_runtime
    from api.routers import fields, observations
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    tenant, farm, field, season = (str(uuid4()) for _ in range(4))
    async with connection() as db:
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'owner')", farm, tenant
        )
        await db.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop,gov,
                                  irrigation_type,lat,lon,elevation_m)
               VALUES($1,$2::uuid,$3,'test',2,'wheat','إب','drip',15,44,2200)""",
            field,
            tenant,
            farm,
        )
        await db.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
               VALUES($1,$2::uuid,$3,'["wheat"]',(CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date-30,'active')""",
            season,
            tenant,
            field,
        )
        monkeypatch.setattr(platform_runtime, "_DB_POOL", db)
        actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
        app = FastAPI()
        app.include_router(fields.router)
        app.include_router(observations.router)
        app.dependency_overrides[platform_runtime.get_current_user] = lambda: actor
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, db, actor, field, season


async def workspace(client, field, status=200):
    response = await client.get(f"/api/v1/fields/{field}/workspace?section=measurements")
    assert response.status_code == status, response.text
    return response.json()


def command(view, code, action, **payload):
    return {
        "request_id": str(uuid4()),
        "code": code,
        "action": action,
        "field_id": view["field_id"],
        "season_id": view["season_id"],
        "scope_digest": view["scope_digest"],
        **payload,
    }


def submission(view, code="C2", values=None, when=None):
    return command(
        view,
        code,
        "submit",
        values=values if values is not None else {"value": 65},
        observed_at=(when or datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        evidence_ref="محطة 8 / سجل-17",
    )


def review(view, item, decision="approved"):
    return command(
        view,
        item["code"],
        "review",
        reading_id=item["request_id"],
        decision=decision,
        review_note="مراجعة أصل السجل",
    )


async def send(client, item, status=200, **extra):
    response = await client.post("/api/v1/observations", json={"measurement": item, **extra})
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json() == {k: item[k] for k in ("request_id", "action", "code")}


def test_independent_review_persists_across_replays_and_disabled_source(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            view = await workspace(client, field)
            assert len(view["catalog"]) == 55 and not view["stored"]
            assert view["season_id"] == season and view["actor_id"] == actor.user_id
            assert view["can_submit"] and view["can_review"] and view["can_configure"]
            assert "C1" in view["reviewable_codes"] and "C7" not in view["reviewable_codes"]
            item = submission(view, "C1", {"max": 28, "min": 11})
            await send(client, item)
            await send(client, item)
            await send(client, {**item, "evidence_ref": "another"}, 409)
            await send(client, submission(view), 409)
            view = await workspace(client, field)
            pending = view["stored"]["C1"]
            assert pending["mode"] == "auto" and pending["approved"] is None
            assert pending["pending"]["id"] == item["request_id"]
            assert view["facts"]["C1"]["status"] != "available"
            await send(client, submission(view, "C1", {"max": 29, "min": 11}), 409)
            await send(client, review(view, item), 403)
            actor.user_id = str(uuid4())
            await send(client, item, 409)
            await send(client, review(view, item), 409)
            decision = review(await workspace(client, field), item)
            await send(client, decision)
            await send(client, decision)
            view = await workspace(client, field)
            assert view["stored"]["C1"]["approved"]["reviewed_by"] == actor.user_id
            assert view["stored"]["C1"]["pending"] is None
            assert view["facts"]["C1"]["source"] == "manual"
            assert view["facts"]["C7"]["values"] == {"value": 17}
            await send(client, review(view, item), 409)
            await send(client, command(view, "C1", "configure", mode="disabled"))
            view = await workspace(client, field)
            assert view["facts"]["C1"]["status"] == "disabled"
            assert view["facts"]["C7"]["status"] != "available"
            await send(client, submission(view, "C1", {"min": 10, "max": 20}), 409)
            await send(client, command(view, "C1", "configure", mode="manual"))
            view = await workspace(client, field)
            assert view["facts"]["C1"]["values"] == {"min": 11, "max": 28}
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 4

    asyncio.run(run())


def test_rejected_fallback_never_replaces_approved_evidence(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, _, actor, field, _):
            for value, decision in [(64, "approved"), (55, "rejected")]:
                item = submission(await workspace(client, field), values={"value": value})
                await send(client, item)
                actor.user_id = str(uuid4())
                await send(client, review(await workspace(client, field), item, decision))
            view = await workspace(client, field)
            c2 = view["stored"]["C2"]
            assert c2["latest"]["status"] == "rejected"
            assert c2["pending"] is None and c2["approved"]["values"] == {"value": 64}
            assert view["facts"]["C2"]["values"] == {"value": 64}

    asyncio.run(run())


def test_price_history_uses_observation_order_and_distinct_utc_days(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, _, actor, field, _):
            day = (datetime.now(UTC) - timedelta(days=3)).replace(hour=12, minute=0)
            for offset, value in [(24, 900), (0, 500), (2, 700)]:
                item = submission(
                    await workspace(client, field),
                    "M1",
                    {"value": value, "currency": "YER", "basis": "kg"},
                    day + timedelta(hours=offset),
                )
                await send(client, item)
                actor.user_id = str(uuid4())
                await send(client, review(await workspace(client, field), item))
            view = await workspace(client, field)
            assert view["stored"]["M1"]["approved"]["values"]["value"] == 900
            assert "approved_history" not in view["stored"]["M1"]
            assert view["facts"]["M3"]["values"]["value"] == pytest.approx(0.125)

    asyncio.run(run())


def test_manual_only_channels_cannot_claim_a_connector(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            view = await workspace(client, field)
            manual = {k for k, v in view["facts"].items() if not v["automatic_supported"]}
            assert len(manual) == 45 and {"M1", "C9", "C10", "C11", "I9"} <= manual
            assert all(view["facts"][k]["mode"] == "manual" for k in manual)
            for code in sorted(manual):
                await send(client, command(view, code, "configure", mode="auto"), 422)
            assert not (await workspace(client, field))["stored"]
            await send(client, command(view, "M1", "configure", mode="disabled"))
            view = await workspace(client, field)
            assert view["facts"]["M1"]["status"] == "disabled"
            await send(client, command(view, "M1", "configure", mode="manual"))
            assert (await workspace(client, field))["stored"]["M1"]["mode"] == "manual"

    asyncio.run(run())


def test_an_unrelated_quote_cannot_displace_the_last_comparable_price(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, _, actor, field, _):
            day = (datetime.now(UTC) - timedelta(days=3)).replace(hour=12, minute=0)
            for offset, value, currency, basis in [
                (0, 700, "YER", "kg"),
                (1, 2, "USD", "kg"),
                (2, 900000, "YER", "t"),
                (24, 900, "YER", "kg"),
            ]:
                item = submission(
                    await workspace(client, field),
                    "M1",
                    {"value": value, "currency": currency, "basis": basis},
                    day + timedelta(hours=offset),
                )
                await send(client, item)
                actor.user_id = str(uuid4())
                await send(client, review(await workspace(client, field), item))
            view = await workspace(client, field)
            assert view["stored"]["M1"]["mode"] == "manual"
            assert view["facts"]["M3"]["values"]["value"] == pytest.approx(0.125)

    asyncio.run(run())


def test_invalid_inputs_cannot_downgrade_to_legacy_or_spoof_auto(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            view = await workspace(client, field)
            item = submission(view)
            for invalid in [
                {"code": "L3"},
                {"code": "S4"},
                {"code": "C7"},
                {"code": "unknown"},
                {"source": "auto"},
                {"actor_id": str(uuid4())},
                {"status": "approved"},
                {"observed_at": "2025-01-01"},
                {"values": {"value": True}},
                {"values": {"value": 101}},
                {"observed_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
                {"observed_at": (datetime.now(UTC) - timedelta(days=7)).isoformat()},
            ]:
                await send(client, {**item, **invalid}, 422)
            await send(client, command(view, "C7", "configure", mode="manual"), 422)
            await send(
                client,
                {"action": "bogus"},
                422,
                tenant_id=actor.tenant_id,
                field_id=field,
                observable_id="C1",
                value=5,
                measured_at="today",
            )
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 0

    asyncio.run(run())


def test_scope_change_and_role_revocation_block_replay_and_leakage(monkeypatch):
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)

    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            from core.canonical_schemas import UserRole

            view = await workspace(client, field)
            item = submission(view)
            await send(client, item)
            actor.role = UserRole.VIEWER
            await send(client, item, 403)
            actor.role = UserRole.AGRONOMIST
            await send(client, item, 403)
            await workspace(client, field, 403)
            actor.role = UserRole.OWNER
            original = actor.tenant_id
            actor.tenant_id = str(uuid4())
            await workspace(client, field, 404)
            await send(client, item, 404)
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", actor.tenant_id)
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 0
            actor.tenant_id = original
            await db.execute("SELECT set_config('app.current_tenant',$1,true)", original)
            await db.execute("UPDATE fields SET area_ha=area_ha+1 WHERE field_id=$1", field)
            await send(client, item, 409)
            assert not (await workspace(client, field))["stored"]
            await db.execute("UPDATE seasons SET status='closed' WHERE field_id=$1", field)
            await send(client, item, 409)
            view = await workspace(client, field)
            assert view["season_id"] is None and not view["stored"]
            assert not any(view[k] for k in ("can_review", "can_submit", "can_configure"))

    asyncio.run(run())


def test_the_journal_answers_for_one_season_and_one_farm(monkeypatch):
    """A setting outlives a redrawn field, never its season; the reader's scope is not enough."""

    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            from api.field_aggregate_ports import measurements

            view = await workspace(client, field)
            await send(client, command(view, "C2", "configure", mode="disabled"))
            farm = await db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", field)

            async def modes(season_id, farm_id):
                rows = await measurements.journal(
                    db, actor.tenant_id, field, season_id, farm_id, "another boundary"
                )
                return [(row["code"], row["mode"]) for row in rows]

            assert await modes(season, farm) == [("C2", "disabled")]
            assert await modes(str(uuid4()), farm) == []
            assert await modes(season, str(uuid4())) == await modes(season, None) == []

    asyncio.run(run())


def test_the_journal_is_written_only_inside_the_callers_transaction(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api.field_aggregate_ports import measurements

    class NoTransaction:
        def is_in_transaction(self):
            return False

    with pytest.raises(RuntimeError, match="measurement_journal_requires_transaction"):
        asyncio.run(measurements.append(NoTransaction()))


def test_specialty_required_even_for_an_independent_owner_when_enabled(monkeypatch):
    async def run():
        monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")
        async with scenario(monkeypatch) as (client, _, actor, field, _):
            item = submission(await workspace(client, field), "E1")
            await send(client, item)
            actor.user_id = str(uuid4())
            view = await workspace(client, field)
            assert view["can_review"] and "E1" not in view["reviewable_codes"]
            await send(client, review(view, item), 403)

    asyncio.run(run())


def test_database_rejects_self_review_and_mutation(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, _, field, _):
            import asyncpg

            await send(client, submission(await workspace(client, field)))
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with db.transaction():
                    await db.execute("""INSERT INTO field_measurement_events
                       (tenant_id,request_id,request_digest,actor_id,farm_id,field_id,season_id,
                        material_digest,code,action,reading_id,decision,review_note)
                    SELECT tenant_id,gen_random_uuid(),request_digest,actor_id,farm_id,field_id,season_id,
                        material_digest,code,'review',request_id,'approved','review'
                      FROM field_measurement_events WHERE action='submit'""")
            for op in [
                "UPDATE field_measurement_events SET code='C1'",
                "DELETE FROM field_measurement_events",
                "TRUNCATE field_measurement_events",
            ]:
                with pytest.raises(asyncpg.PostgresError) as err:
                    async with db.transaction():
                        await db.execute(op)
                assert err.value.sqlstate in ("42501", "55000")
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 1

    asyncio.run(run())


def test_all_51_channels_roundtrip_and_only_field_facts_reach_decision_context(monkeypatch):
    async def run():
        monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            from api.field_readiness import advisor_field_facts, context_for_field
            from api.platform_runtime import tenant_connection
            from api.recommendations_hub import read_field_inputs
            from test_measurement_catalog import SAMPLES

            prior = SAMPLES["FK1"]
            view = await workspace(client, field)
            await send(client, submission(view, "FK1", prior), 422)
            await db.execute(
                """UPDATE fields SET geometry='{"type":"Polygon","coordinates":[[
                     [44.259,15.269],[44.261,15.269],[44.261,15.271],
                     [44.259,15.271],[44.259,15.269]]]}'
                   WHERE field_id=$1""",
                field,
            )
            view = await workspace(client, field)
            await send(client, submission(view, "FK1", {**prior, "lon": 41.0}), 422)
            recorder, reviewer = actor.user_id, str(uuid4())
            # The same 49 fixtures drive the unit contract and both real HTTP routes.
            # A second local price from a distinct UTC day is needed to derive M3.
            now = datetime.now(UTC) - timedelta(minutes=10)
            for code, values in [*SAMPLES.items(), ("M1", {**SAMPLES["M1"], "value": 80})]:
                actor.user_id = recorder
                when = now - timedelta(days=1) if code == "M1" and values["value"] == 80 else now
                item = submission(await workspace(client, field), code, values, when)
                await send(client, item)
                actor.user_id = reviewer
                await send(client, review(await workspace(client, field), item))
            view = await workspace(client, field)
            assert set(view["stored"]) == set(SAMPLES)
            assert all(r["approved"] and not r["pending"] for r in view["stored"].values())
            available = {k for k, v in view["facts"].items() if v["status"] == "available"}
            assert available == set(SAMPLES) | {"M3", "C7"}
            assert {k for k, v in view["facts"].items() if v["source"] == "manual"} == set(SAMPLES)
            assert view["facts"]["G2"]["values"]["moisture_pct"] == 25
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 100
            async with tenant_connection(actor) as conn:
                inputs = await read_field_inputs(conn, actor, field)
                context = await context_for_field(conn, inputs, now=datetime.now(UTC))
                advisor = await advisor_field_facts(
                    conn, actor, field, {"season_id": season}, [], True, True
                )
            facts = context["field_facts"]
            assert facts["context_only"] == ["FK1", "R8b"]
            assert available & set(facts["observed"]) == available - {"FK1", "R8b"}
            assert {"S3", "S4", "I3", "L3"} <= set(facts["blocking"])
            assert not context["unsupported_observables"]
            assert not {"FK1", "R8b", "M1", "M2", "M3"} & set(advisor["observed"])
            assert advisor["facts_id"] == facts["facts_id"]
            for private in (recorder, reviewer, item["evidence_ref"], "مراجعة أصل السجل"):
                assert private not in str(advisor) and private not in str(context)

    asyncio.run(run())


def test_granted_worker_records_and_granted_specialist_reviews_only_in_scope(monkeypatch):
    async def run():
        from test_guarded_irrigation_calibration_live_pg import _seedable_connection

        monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
        monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")
        async with scenario(monkeypatch, connection=_seedable_connection) as (
            client,
            db,
            actor,
            field,
            _,
        ):
            from api.platform_runtime import tenant_connection
            from api.routers.rbac import grant_specialty, revoke_specialty
            from core.canonical_schemas import UserRole

            worker, specialist = str(uuid4()), str(uuid4())
            owner = actor.user_id
            await db.execute(
                """INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by)
                   SELECT tenant_id,unnest($2::text[]),farm_id,'fixture' FROM fields WHERE field_id=$1""",
                field,
                [worker, specialist],
            )
            await db.execute(db.application_role)
            async with tenant_connection(actor) as conn:
                await grant_specialty(
                    conn, actor, specialist, "soil", reason="soil review training"
                )
            actor.user_id, actor.role = worker, UserRole.WORKER
            view = await workspace(client, field)
            assert view["can_submit"] and not view["can_review"] and not view["can_configure"]
            await send(client, command(view, "S1", "configure", mode="manual"), 403)
            item = submission(view, "S1", {"value": 21})
            await send(client, item)
            actor.user_id, actor.role = specialist, UserRole.AGRONOMIST
            view = await workspace(client, field)
            assert "S1" in view["reviewable_codes"] and "E1" not in view["reviewable_codes"]
            decision = review(view, item)
            await send(client, decision)
            actor.user_id, actor.role = owner, UserRole.OWNER
            async with tenant_connection(actor) as conn:
                await revoke_specialty(conn, actor, specialist, "soil", reason="end of scope")
            actor.user_id, actor.role = specialist, UserRole.AGRONOMIST
            await send(client, decision, 403)
            actor.user_id = str(uuid4())
            await workspace(client, field, 404)
            await send(client, decision, 404)

    asyncio.run(run())


def test_the_platform_login_writes_the_journal_only_through_its_owner(monkeypatch):
    """With the owner routines installed the login has no INSERT on the journal of the field service."""

    async def run():
        import asyncpg
        from test_guarded_irrigation_calibration_live_pg import _seedable_connection

        from scripts.staging import writer_cutover as cut

        async with scenario(monkeypatch, connection=_seedable_connection) as (
            client,
            db,
            actor,
            field,
            _,
        ):
            # Roles, routines and grants disappear with the outer transaction.
            for login in cut.LOGINS.values():
                if not await db.fetchval("SELECT to_regrole($1) IS NOT NULL", login):
                    await db.execute(f"CREATE ROLE {login} LOGIN NOINHERIT NOBYPASSRLS")
            login = cut.LOGINS["sahool-platform"]
            ops = cut.records()
            owner = next(
                op["definer"] for op in ops.values() if op["table"] == "field_measurement_events"
            )
            await db.execute(f"CREATE SCHEMA IF NOT EXISTS {cut.SCHEMA}")
            await db.execute(f"GRANT USAGE ON SCHEMA public, {cut.SCHEMA} TO {login}")
            await cut._install_group(
                db, owner, {k: v for k, v in ops.items() if v["definer"] == owner}
            )
            await db.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {login}")
            await db.execute(f"GRANT UPDATE ON seasons TO {login}")
            await db.execute(
                f"REVOKE INSERT, UPDATE, DELETE ON field_measurement_events FROM {login}"
            )
            await db.execute(f"SET LOCAL ROLE {login}")
            monkeypatch.setenv("SAHOOL_OWNER_CALLS", "legacy")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with db.transaction():
                    await db.execute("INSERT INTO field_measurement_events DEFAULT VALUES")

            monkeypatch.setenv("SAHOOL_OWNER_CALLS", "required")
            view = await workspace(client, field)
            item = submission(view, "S1", {"value": 21})
            await send(client, item)
            await send(client, item)
            view = await workspace(client, field)
            await send(client, review(view, item), 403)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))
            stored = (await workspace(client, field))["stored"]["S1"]
            assert stored["approved"]["id"] == item["request_id"]
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 2

    asyncio.run(run())


def test_old_request_shapes_stay_on_their_original_paths(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (_, _, actor, field, _):
            from api.api_models import ObservationRequest
            from api.irrigation_observations import TaskIrrigationObservationRequest
            from api.routers.observations import ObservationInput
            from pydantic import TypeAdapter

            adapter = TypeAdapter(ObservationInput)
            old = adapter.validate_python(
                {
                    "tenant_id": actor.tenant_id,
                    "field_id": field,
                    "observable_id": "C5",
                    "value": 0,
                    "measured_at": "2025-01-01",
                }
            )
            assert type(old) is ObservationRequest
            task = adapter.validate_python(
                {
                    "task_id": str(uuid4()),
                    "irrigation_observation": {
                        "observation_id": str(uuid4()),
                        "execution_id": str(uuid4()),
                        "source": "farmer_task",
                        "outcome": "irrigated",
                        "occurred_at": datetime.now(UTC) - timedelta(minutes=5),
                        "quantity_method": "unknown",
                    },
                }
            )
            assert type(task) is TaskIrrigationObservationRequest

    asyncio.run(run())


@pytest.mark.asyncio
async def test_context_change_during_weather_stops_projection(monkeypatch):
    """A closed season between the two real reads must prevent any field projection."""
    from unittest.mock import AsyncMock

    async with scenario(monkeypatch) as (client, db, _actor, field, season):
        from api import field_state_projection
        from api import recommendations_hub as recommendation_context_loader

        async def close_season(*args):
            result = await db.execute(
                "UPDATE seasons SET status='closed' WHERE season_id=$1 AND field_id=$2",
                season,
                field,
            )
            assert result == "UPDATE 1"
            return False, frozenset()

        monkeypatch.setattr(recommendation_context_loader, "load_weather", close_season)
        projection = AsyncMock()
        monkeypatch.setattr(field_state_projection, "recompute_field_state", projection)
        refusal = await client.get(f"/api/v1/fields/{field}/recommendations")
        assert refusal.status_code == 409 and refusal.json()["detail"] == "field_context_changed"
        projection.assert_not_awaited()


@pytest.mark.parametrize("code", ["C9", "C10", "C11", "I9"])
def test_reviewed_concentration_replay_is_workspace_only(monkeypatch, code):
    async def run():
        monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            from api.field_readiness import read_measurements
            from api.platform_runtime import tenant_connection
            from api.recommendations_hub import read_field_inputs

            view = await workspace(client, field)
            await send(client, command(view, code, "configure", mode="auto"), 422)
            item = submission(view, code, {"value": 0})
            await send(client, item)
            await send(client, dict(item))
            await send(client, {**item, "values": {"value": 9}}, 409)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))
            current = await workspace(client, field)
            assert current["facts"][code]["values"] == {"value": 0}
            assert current["facts"][code]["source"] == "manual"
            assert not current["facts"][code]["automatic_supported"]
            assert await db.fetchval("SELECT count(*) FROM field_measurement_events") == 2
            async with tenant_connection(actor) as conn:
                inputs = await read_field_inputs(conn, actor, field)
                assert code not in await read_measurements(conn, inputs, datetime.now(UTC), [])

    asyncio.run(run())
