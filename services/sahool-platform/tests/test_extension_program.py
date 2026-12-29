"""Field extension. For live checks use a disposable migrated Postgres cluster.

DOK_LIVE_MIGRATED=1 and DOK_TEST_DSN opt in to seeding synthetic data. Use a
fresh database: journal events are retained and cannot be deleted. Runtime calls
use a restricted, non-owner role with ordinary tenant_connection and server grants.
"""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from api import platform_runtime
from api.extension_program import (
    ExtensionRequest,
    _active,
    _can_review,
    read_extension,
    record_extension,
)
from api.routers import decision_impact, observations
from core.canonical_schemas import UserRole, UserSchema
from core.work_order_from_recommendation import build_work_order_outcome
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter, ValidationError


def person(actor="owner", tenant=None):
    roles = {
        "farmer": "worker",
        "engineer": "agronomist",
        "reviewer": "manager",
        "stranger": "agronomist",
    }
    return UserSchema(actor, tenant or str(uuid4()), UserRole(roles.get(actor, actor)), actor)


def envelope(cmd, rev=0, **extra):
    return {
        "field_id": "f",
        "season_id": "s",
        "event_id": str(uuid4()),
        "expected_revision": rev,
        "extension": cmd,
        **extra,
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "changes",
    [
        {"extension": {"kind": "review", "verdict": "reviewed", "reason": "   "}},
        {"extension": {"kind": "flow_meter", "metered_m3": 100}},
        {"extension": {"kind": "unknown"}},
        {"extension": None},
        {"task_id": "incompatible"},
        {"expected_revision": True},
        {"expected_revision": -1},
        {"tenant_id": str(uuid4())},
        {"measurement": {}},
        {"irrigation_observation": {}},
    ],
)
def test_bad_commands_never_reach_legacy_queue(changes):
    body = (
        envelope(
            {"kind": "consent", "grant": False, "reviewer_id": "review", "purpose": "impact_review"}
        )
        | changes
    )
    with pytest.raises(ValidationError):
        TypeAdapter(ExtensionRequest | observations.ObservationInput).validate_python(body)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_default_off_before_db(monkeypatch):
    monkeypatch.delenv("SAHOOL_EXTENSION_EVIDENCE", raising=False)
    req = ExtensionRequest.model_validate(
        envelope({"kind": "recommendation", "work_order_id": str(uuid4())})
    )
    for call in (read_extension(person(), "f", "s"), record_extension(person(), req)):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404


@pytest.mark.unit
def test_reviewer_is_neither_author_nor_executor_and_consent_expires():
    now = datetime.now(UTC)
    consent = dict(
        kind="consent",
        grant=True,
        actor="farmer",
        reviewer_id="reviewer",
        expires_at=(now + timedelta(days=1)).isoformat(),
    )
    history = [consent, dict(kind="impact", actor="engineer")]
    assert _can_review(history, person("reviewer"), now)
    assert not _can_review(history, person("stranger"), now)
    assert not _can_review(
        history + [dict(actor="reviewer", kind="register")], person("reviewer"), now
    )
    assert not _can_review(
        history + [dict(actor="another", kind="verification", executor="reviewer")],
        person("reviewer"),
        now,
    )
    assert not _active(history, now + timedelta(days=1))
    assert not _active(history + [consent | dict(grant=False)], now)


@pytest.mark.skipif(
    os.getenv("DOK_LIVE_MIGRATED") != "1", reason="isolated migrated PostgreSQL required"
)
@pytest.mark.integration
@pytest.mark.asyncio
async def test_extension_http_live(monkeypatch):
    import asyncpg

    tenant = str(uuid4())
    other = str(uuid4())
    suffix = uuid4().hex[:12]
    farm = "farm" + suffix
    f, c = "f" + suffix, "c" + suffix
    task, wo = uuid4(), uuid4()
    role = "dok_" + suffix
    dsn = os.environ["DOK_TEST_DSN"]
    db = await asyncpg.connect(dsn)
    pool = None
    try:
        # Privileged setup for this disposable fixture only.
        await db.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        await db.execute(
            f"GRANT SELECT ON fields,farms,seasons,work_orders,recommendations,field_tasks,farm_access_grants,extension_events,as_applied_irrigation_runs,irrigation_manual_executions TO {role}"
        )
        await db.execute(f"GRANT INSERT ON extension_events TO {role}")
        await db.execute(
            "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'synthetic',$2,'Asia/Aden')",
            farm,
            tenant,
        )
        for actor in ["farmer", "engineer", "reviewer"]:
            await db.execute(
                "INSERT INTO farm_access_grants(tenant_id,farm_id,user_id,granted_by) VALUES($1,$2,$3,'owner')",
                tenant,
                farm,
                actor,
            )
        for field in (f, c):
            await db.execute(
                """INSERT INTO fields(tenant_id,field_id,farm_id,name,area_ha,soil_type,crop)
                    VALUES($1,$2,$3,$2,2,'loam','wheat')""",
                tenant,
                field,
                farm,
            )
            for tag, status, offset in (("old", "closed", 365), ("new", "active", 0)):
                await db.execute(
                    """INSERT INTO seasons(tenant_id,field_id,season_id,status,irrigation_type,crops,sowing_date,season_end)
                   VALUES($1,$2,$3,$4,'pivot','["wheat"]',CURRENT_DATE-($5::int+50),CURRENT_DATE-($5::int-30))""",
                    tenant,
                    field,
                    field + tag,
                    status,
                    offset,
                )
        await db.execute(
            """INSERT INTO recommendations(tenant_id,field_id,rec_id,delivered,recommendation,crop,provenance)
             VALUES($1,$2,'rec',true,$3::jsonb,'wheat',$4::jsonb)""",
            tenant,
            f,
            json.dumps(dict(wo_type="scouting")),
            json.dumps(
                {"input_snapshot": {"canonical_agronomic_context": {"season_id": f + "new"}}}
            ),
        )
        await db.execute(
            """INSERT INTO field_tasks(tenant_id,field_id,task_id,task_type,source_agent,source_event_type)
            VALUES($1,$2,$3,'scouting','work-order','WORK_ORDER_CREATED')""",
            tenant,
            f,
            task,
        )
        await db.execute(
            """INSERT INTO work_orders(tenant_id,field_id,work_order_id,recommendation_id,wo_type,payload)
            VALUES($1,$2,$3,'rec','scouting',$4::jsonb)""",
            tenant,
            f,
            wo,
            json.dumps({"field_task_id": str(task)}),
        )

        async def restrict(conn):
            await conn.execute(f"SET ROLE {role}")
            assert not await conn.fetchval(
                "SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname=current_user"
            )

        pool = await asyncpg.create_pool(dsn, setup=restrict, min_size=1, max_size=4)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        assert platform_runtime.get_pool() is pool
        monkeypatch.setenv("SAHOOL_EXTENSION_EVIDENCE", "1")
        monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
        app = FastAPI()
        app.include_router(observations.router)
        app.include_router(decision_impact.router)

        async def subject(request: Request):
            return person(request.headers["actor"], request.headers.get("tenant", tenant))

        app.dependency_overrides[platform_runtime.get_current_user] = subject
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            def body(rev, kind, **values):
                return envelope(dict(kind=kind, **values), rev, field_id=f, season_id=f + "new")

            async def post(actor, payload, status=200):
                r = await client.post(
                    "/api/v1/observations", headers={"actor": actor}, json=payload
                )
                assert r.status_code == status, (r.status_code, r.text)
                return r.json()

            async def read(actor, status=200, t=tenant):
                r = await client.get(
                    "/api/v1/decision/impact",
                    params={"field_id": f, "extension_season_id": f + "new"},
                    headers={"actor": actor, "tenant": t},
                )
                assert r.status_code == status, (r.status_code, r.text)
                return r.json()

            def report(field, old):
                key = field + ("old" if old else "new")
                return dict(
                    tenant_id=tenant,
                    field_id=field,
                    season_id=key,
                    period_id="prior" if old else "current",
                    crop_id="wheat",
                    area_ha=2,
                    soil_class="loam",
                    irrigation_method="pivot",
                    evidence_id=key,
                    observed_at=(datetime.now(UTC) - timedelta(days=365 if old else 0)).isoformat(),
                    yield_kg=2000 if old else (3000 if field == f else 2200),
                    revenue=5000,
                    total_cost=2700,
                    currency="YER",
                    energy_kwh=100,
                    energy_ref="energy" + key,
                    grid_kg_co2e_per_kwh=0.4,
                    factor_ref="grid",
                )

            assert (await read("owner"))["review_status"] == "unregistered"
            reg = body(
                0,
                "register",
                group_id="demo",
                farmer_id="farmer",
                lead_farmer=True,
                agronomist_id="engineer",
            )
            await post("engineer", reg, 403)
            a, b = await asyncio.gather(post("owner", reg), post("owner", reg))
            assert {a["replayed"], b["replayed"]} == {True, False}
            await post("owner", reg | {"expected_revision": 1}, 409)
            await read("owner", 404, other)
            await read("stranger", 404)
            await read("reviewer", 403)
            await read("viewer", 403)
            consent = body(
                1,
                "consent",
                reviewer_id="reviewer",
                purpose="impact_review",
                grant=True,
                expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            )
            await post("engineer", consent, 403)
            await post("farmer", consent)
            await post("engineer", body(2, "recommendation", work_order_id=str(wo)), 409)
            base = body(
                2,
                "baseline",
                baseline=report(f, True),
                control_baseline=report(c, True),
                control_season_id=c + "new",
            )
            invalid = base["extension"]["baseline"] | {"observed_at": datetime.now(UTC).isoformat()}
            await post(
                "engineer", base | {"extension": base["extension"] | {"baseline": invalid}}, 422
            )
            unknown = base["extension"]["baseline"] | {"metered_m3": 4, "meter_ref": str(uuid4())}
            await post(
                "engineer", base | {"extension": base["extension"] | {"baseline": unknown}}, 422
            )
            await post("engineer", base)
            for crop, kind in (
                ("tomato", "scouting"),
                ("wheat", "irrigation"),
                ("wheat", "scouting"),
            ):
                wrong_order, wrong_task = uuid4(), uuid4()
                await db.execute(
                    """INSERT INTO recommendations(tenant_id,field_id,rec_id,delivered,recommendation,crop,provenance)
                    VALUES($1,$2,$3,true,$4::jsonb,$5,$6::jsonb)""",
                    tenant,
                    f,
                    kind + crop,
                    json.dumps(dict(season_id=f + "new", wo_type=kind)),
                    crop,
                    json.dumps(
                        {
                            "input_snapshot": {
                                "canonical_agronomic_context": {
                                    "season_id": f
                                    + ("old" if (crop, kind) == ("wheat", "scouting") else "new")
                                }
                            }
                        }
                    ),
                )
                await db.execute(
                    """INSERT INTO field_tasks(tenant_id,field_id,task_id,task_type,source_agent,source_event_type)
                    VALUES($1,$2,$3,'scouting','work-order','WORK_ORDER_CREATED')""",
                    tenant,
                    f,
                    wrong_task,
                )
                await db.execute(
                    """INSERT INTO work_orders(tenant_id,field_id,work_order_id,recommendation_id,wo_type,payload)
                    VALUES($1,$2,$3,$4,'scouting',$5::jsonb)""",
                    tenant,
                    f,
                    wrong_order,
                    kind + crop,
                    json.dumps({"field_task_id": str(wrong_task)}),
                )
                await post(
                    "engineer", body(3, "recommendation", work_order_id=str(wrong_order)), 409
                )
            await post("engineer", body(3, "recommendation", work_order_id=str(wo)))
            response = body(
                4, "response", task_id=str(task), decision="accepted", reason="will scout"
            )
            current = await read("farmer")
            assert current["pending_task_id"] == str(task) and current["revision"] == 4
            assert current["pending_task_type"] == "scouting"
            assert current["reviewer_id"] == "reviewer" and "impact" not in current
            await post("engineer", response, 403)
            await db.execute(
                "UPDATE seasons SET crops=$2::jsonb WHERE season_id=$1",
                f + "new",
                json.dumps(["tomato"]),
            )
            await post("farmer", response, 409)
            await db.execute(
                "UPDATE seasons SET crops=$2::jsonb WHERE season_id=$1",
                f + "new",
                json.dumps(["wheat"]),
            )
            await post("farmer", response)
            assert (await read("engineer"))["decision_reason"] == "will scout"
            verify = body(
                5,
                "verification",
                task_id=str(task),
                decision="observed",
                evidence_ref="site-note",
                reason="inspected",
            )
            await post("engineer", verify, 409)
            outcome = build_work_order_outcome(
                dict(recommendation_id="rec"),
                task_id=str(task),
                result="achieved",
                evidence_ref="photo",
                recorded_by="farmer",
            )
            await db.execute(
                "UPDATE field_tasks SET status='completed',completed_at=clock_timestamp() WHERE task_id=$1",
                task,
            )
            await post("engineer", verify, 409)
            await db.execute(
                "UPDATE work_orders SET payload=payload||$2::jsonb WHERE work_order_id=$1",
                wo,
                json.dumps({"outcome": outcome}),
            )
            await post("engineer", verify)
            after = body(6, "impact", current=report(f, False), control=report(c, False))
            await post("engineer", after)
            data = await read("reviewer")
            assert data["can_review"] and not (await read("engineer"))["can_review"]
            assert data["impact"]["difference_in_differences"]["yield_kg_ha"] == 400
            assert data["impact"]["current"]["kg_per_m3"] is None
            assert "site-note" not in json.dumps(data) and "decision_reason" not in data
            review = body(7, "review", verdict="reviewed", reason="checked paired evidence")
            await post("engineer", review, 403)
            await db.execute("UPDATE field_tasks SET status='cancelled' WHERE task_id=$1", task)
            await post("reviewer", review, 409)
            await read("reviewer", 409)
            await db.execute("UPDATE field_tasks SET status='completed' WHERE task_id=$1", task)
            await post("reviewer", review)
            assert (await read("reviewer"))["review_status"] == "reviewed"
            await post(
                "farmer",
                body(8, "consent", reviewer_id="reviewer", purpose="impact_review", grant=False),
            )
            await read("reviewer", 403)
            assert (await read("owner"))["revision"] == 9
            await db.execute(
                "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'moved',$2,'Asia/Aden')",
                farm + "b",
                tenant,
            )
            await db.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", farm + "b", f)
            await read("owner", 404)
            await post("owner", reg, 404)
            await db.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", farm, f)
            async with pool.acquire() as conn:
                assert await conn.fetchval("SELECT count(*) FROM extension_events") == 0
            with pytest.raises(asyncpg.PostgresError, match="extension_event_immutable"):
                await db.execute("DELETE FROM extension_events WHERE tenant_id=$1", tenant)
    finally:
        if pool:
            await pool.close()
        await db.execute(f"DROP OWNED BY {role}")
        await db.execute(f"DROP ROLE {role}")
        await db.close()
