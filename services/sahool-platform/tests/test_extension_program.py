"""Field extension. For live checks use a disposable migrated Postgres cluster.

DOK_LIVE_MIGRATED=1 and DOK_TEST_DSN opt in to seeding synthetic data. Use a
fresh database: journal events are retained and cannot be deleted. Runtime calls
use a restricted, non-owner role with ordinary tenant_connection and server grants.
"""

import asyncio
import json
import os
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from api import execution_feedback, platform_runtime
from api.execution_feedback import (
    ExtensionRequest,
    _active,
    _assignment_basis,
    _can_review,
    _may_withdraw,
    read_extension,
    record_extension,
)
from api.routers import decision_impact, observations
from core.canonical_schemas import UserRole, UserSchema
from core.recommendation_engine import generate_recommendation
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
        "bystander": "worker",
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


async def _check_reviewed_visit(db, tenant, field, control, post, read, report):
    """Run a separate extension journal without a synthetic recommendations row."""
    from pathlib import Path

    with pytest.MonkeyPatch.context() as paths:
        paths.syspath_prepend(str(Path(__file__).resolve().parents[2] / "field-management-service"))
        from fm_task_inspection import evidence_digest

    def command(revision, kind, **values):
        return envelope(
            dict(kind=kind, **values), revision, field_id=field, season_id=field + "new"
        )

    await post(
        "owner",
        command(
            0,
            "register",
            group_id="followup",
            farmer_id="farmer",
            lead_farmer=False,
            agronomist_id="engineer",
        ),
    )
    await post(
        "engineer",
        command(
            1,
            "baseline",
            baseline=report(field, True),
            control_baseline=report(control, True),
            control_season_id=control + "new",
        ),
    )
    # Seed owner data under the actual v274-v277 inspection constraints. The
    # inspector and the reviewer are different people. Closing requires approval.
    trap, pin = "trap-" + field, "pin-" + field
    inspection, task, order = uuid4(), uuid4(), uuid4()
    scope = tenant, field
    await db.execute(
        """INSERT INTO iot_devices(tenant_id,field_id,device_id,name,type)
           VALUES($1,$2,$3,'monitor','camera')""",
        *scope,
        trap,
    )
    telemetry = await db.fetchval(
        """INSERT INTO device_telemetry(tenant_id,field_id,device_id,sensor_type,value,unit,
                                         channel_id,recorded_at,recorded_at_declared)
           VALUES($1,$2,$3,'pest_count',5,'count','aphid',clock_timestamp(),true)
           RETURNING telemetry_id""",
        *scope,
        trap,
    )
    await db.execute(
        """INSERT INTO scouting_pins(tenant_id,field_id,pin_id,lat,lng,issue_category,crop,issue_code)
           VALUES($1,$2,$3,15.37,44.19,'pest','wheat','wheat.aphid')""",
        *scope,
        pin,
    )
    await db.execute(
        """INSERT INTO field_tasks(tenant_id,field_id,task_id,task_type,source_scouting_pin_id,assigned_to)
           VALUES($1,$2,$3,'scouting',$4,'inspector')""",
        *scope,
        inspection,
        pin,
    )
    photo_sha = "b" * 64
    photo = await db.fetchval(
        """INSERT INTO scout_photo_evidence
              (tenant_id,field_id,pin_id,object_ref,content_sha256,mime_type,size_bytes,
               image_width,image_height,uploaded_by)
           VALUES($1,$2,$3,$4,$5,'image/jpeg',100,10,10,'inspector') RETURNING evidence_id""",
        *scope,
        pin,
        f"s3://fixture/scouting-photos/v1/{tenant}/{pin}/{photo_sha}",
        photo_sha,
    )
    await db.execute(
        """INSERT INTO inspection_evidence_versions
              (tenant_id,field_id,task_id,version,pin_id,notes,photo_evidence_id,
               photo_content_sha256,digest,recorded_by)
           VALUES($1,$2,$3,1,$4,'aphids',$5,$6,$7,'inspector')""",
        *scope,
        inspection,
        pin,
        photo,
        photo_sha,
        evidence_digest(photo, photo_sha, "aphids"),
    )
    await db.executemany(
        """INSERT INTO inspection_handoffs
              (tenant_id,field_id,task_id,revision,action,previous_assignee,assignee,actor,reason,evidence_version)
           VALUES($1,$2,$3,$4,$5,'inspector','inspector',$6,$7,$8)""",
        [
            (*scope, inspection, 1, "accept", "inspector", None, None),
            (*scope, inspection, 2, "submit", "inspector", "aphids", 1),
            (*scope, inspection, 3, "approve", "reviewer", "confirmed", 1),
        ],
    )
    await db.execute(
        "UPDATE field_tasks SET status='completed',completed_at=clock_timestamp() WHERE task_id=$1",
        inspection,
    )
    reason = "Recount aphids on the next visit"
    visit = command(
        2,
        "pest_visit",
        trap_id=trap,
        telemetry_id=telemetry,
        pin_id=pin,
        follow_up_reason=reason,
    )
    await post("farmer", visit, 403)
    issued = await post("engineer", visit)
    assert issued["event_id"] == visit["event_id"]
    await db.execute(
        """INSERT INTO field_tasks(tenant_id,field_id,task_id,task_type,source_agent,source_event_type)
           VALUES($1,$2,$3,'scouting','work-order','WORK_ORDER_CREATED')""",
        *scope,
        task,
    )
    await db.execute(
        """INSERT INTO work_orders(tenant_id,field_id,work_order_id,recommendation_id,wo_type,payload)
           VALUES($1,$2,$3,$4,'scouting',$5::jsonb)""",
        *scope,
        order,
        "visit:" + issued["event_id"],
        json.dumps({"field_task_id": str(task)}),
    )
    await post("engineer", command(3, "recommendation", work_order_id=str(order)))
    pending = await read("farmer", target=field)
    assert pending["pending_task_id"] == str(task) and pending["pending_task_type"] == "scouting"
    assert pending["pending_scouting_reason"] == reason and not pending["pending_task_stale"]
    # The v277 trigger appends a reopen handoff, invalidating the evidence
    # previously approved. The outstanding order cannot be accepted anymore.
    async with db.transaction():
        await db.execute("SELECT set_config('app.current_user_id','reviewer',true)")
        await db.execute(
            "UPDATE field_tasks SET status='pending',completed_at=NULL WHERE task_id=$1", inspection
        )
    assert (
        await db.fetchval(
            "SELECT action FROM inspection_handoffs WHERE task_id=$1 ORDER BY revision DESC LIMIT 1",
            inspection,
        )
        == "reopen"
    )
    stale = await read("farmer", target=field)
    assert stale["pending_task_stale"] and stale["pending_scouting_reason"] is None
    refusal = await post(
        "farmer",
        command(4, "response", task_id=str(task), decision="accepted", reason="will scout"),
        409,
    )
    assert refusal["detail"] == "stale_visit_follow_up"
    assert (
        await db.fetchval(
            "SELECT max(revision) FROM extension_events WHERE tenant_id=$1 AND field_id=$2", *scope
        )
        == 4
    )
    await post(
        "farmer",
        command(
            4, "response", task_id=str(task), decision="rejected", reason="inspection reopened"
        ),
    )
    assert (await read("farmer", target=field))["pending_task_id"] is None
    # Next, orders that name a visit without a reason, another kind of work, or no visit at all.
    unasked = {k: v for k, v in visit["extension"].items() if k != "follow_up_reason"}
    plain = command(5, "pest_visit") | {"extension": unasked}
    await post("engineer", plain)

    async def next_order(names, kind="scouting", task_id=None):
        new_task, new_order = task_id or uuid4(), uuid4()
        if task_id is None:
            await db.execute(
                """INSERT INTO field_tasks(tenant_id,field_id,task_id,task_type,source_agent,
                                           source_event_type)
                   VALUES($1,$2,$3,$4,'work-order','WORK_ORDER_CREATED')""",
                *scope,
                new_task,
                kind,
            )
        await db.execute(
            """INSERT INTO work_orders(tenant_id,field_id,work_order_id,recommendation_id,wo_type,payload)
               VALUES($1,$2,$3,$4,$5,$6::jsonb)""",
            *scope,
            new_order,
            names,
            kind,
            json.dumps({"field_task_id": str(new_task), "season_id": field + "new"}),
        )
        refused = await post(
            "engineer", command(6, "recommendation", work_order_id=str(new_order)), 409
        )
        return refused["detail"]

    asked = "visit:" + issued["event_id"]
    assert await next_order("visit:" + plain["event_id"]) == "visit_follow_up_required"
    assert await next_order(asked, "irrigation") == "visit_follow_up_required"
    assert await next_order("visit:" + str(uuid4())) == "unbound_recommendation_task"
    # The inspection itself is not its own follow-up.
    await db.execute(
        """UPDATE field_tasks SET source_agent='work-order',source_event_type='WORK_ORDER_CREATED'
            WHERE task_id=$1""",
        inspection,
    )
    assert await next_order(asked, task_id=inspection) == "visit_follow_up_required"
    await db.execute(
        """INSERT INTO recommendations(tenant_id,field_id,rec_id,delivered,recommendation,crop,provenance)
           VALUES($1,$2,$3,true,'{"wo_type":"scouting"}','wheat','{}')""",
        *scope,
        asked,
    )
    assert await next_order(asked) == "visit_follow_up_required"


@pytest.mark.unit
@pytest.mark.parametrize("grade", ["HIGH", "MEDIUM", "LOW"])
def test_engine_summary_allows_only_seasonal_scouting(grade):
    record = generate_recommendation({"quality_grade": grade}).to_log_dict()
    assert _assignment_basis(record, "scouting", "s") == "agronomist_scouting"
    assert _assignment_basis(record, "scouting", None) is None
    for kind in ("irrigation", "spraying", "fertilization", "harvest"):
        assert _assignment_basis(record, kind, "s") is None
    for change in (
        {"wo_type": "irrigation"},
        {"recommended_operation": "irrigation"},
        {"status": "blocked"},
        {"headline": " "},
        {"quality_grade": "UNKNOWN"},
        {"guardrail_blocked": True},
        {"confidence": "blocked"},
        {"headline": 5},
    ):
        assert _assignment_basis(record | change, "scouting", "s") is None
    assert _assignment_basis(record | {"wo_type": "scouting"}, "scouting", "s") == "stored_action"
    for unreadable in (None, [], "scouting"):
        assert _assignment_basis(unreadable, "scouting", "s") is None


@pytest.mark.unit
@pytest.mark.parametrize("switch", ["0", "1"])
def test_a_recommendation_carries_its_season_only_with_the_journal_on(monkeypatch, switch):
    from api.recommendations_hub import record_canonical_context

    monkeypatch.setenv("SAHOOL_EXTENSION_EVIDENCE", switch)
    enriched = {}
    record_canonical_context(enriched, {"season_id": "s"})
    stamped = enriched["provenance"].get("extension_issued_season_id")
    assert stamped == ("s" if switch == "1" else None)


@pytest.mark.unit
def test_the_day_of_an_observation_is_the_farms_day():
    season = {
        "timezone": "Asia/Aden",
        "sowing_date": date(2026, 9, 1),
        "season_end": date(2026, 9, 30),
    }
    # 22:00 UTC is already the next day in Aden.
    assert execution_feedback._in_season(season, datetime(2026, 8, 31, 22, tzinfo=UTC))
    assert not execution_feedback._in_season(season, datetime(2026, 9, 30, 22, tzinfo=UTC))


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"follow_up_reason": None},
        {"actor": "stranger"},
        {"crop_id": "barley"},
        {"status": "visit_pending"},
        {"kind": "soil_plan"},
        {"event_id": "another"},
    ],
)
async def test_a_follow_up_rests_on_the_agronomists_own_reviewed_visit(change):
    visit = {
        "event_id": "visit",
        "kind": "pest_visit",
        "follow_up_reason": "count again",
        "actor": "engineer",
        "crop_id": "wheat",
        "status": "reviewed_visit",
        "visit_task_id": "inspection",
    }
    events = [{"event_id": "start", "agronomist_id": "engineer"}, visit | change]
    task = {
        "visit_id": "visit",
        "wo_type": "scouting",
        "task_id": "next",
        "recommendation_row": None,
    }
    with pytest.raises(HTTPException) as refused:
        await execution_feedback._visit_follow_up(None, ("t", "f", "s"), task, events, "wheat")
    assert refused.value.detail == "visit_follow_up_required"


@pytest.mark.unit
@pytest.mark.parametrize("state", [None, "limited", "pending_lab"])
def test_blocked_engine_cannot_authorize_even_typed_scouting(state):
    record = generate_recommendation({"quality_grade": "BLOCKED"}, field_state=state).to_log_dict()
    assert _assignment_basis(record, "scouting", "s") is None
    assert _assignment_basis(record | {"wo_type": "scouting"}, "scouting", "s") is None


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
def test_bad_commands_never_reach_legacy_queue(changes, monkeypatch):
    monkeypatch.setenv("SAHOOL_EXTENSION_EVIDENCE", "1")
    body = (
        envelope(
            {"kind": "consent", "grant": False, "reviewer_id": "review", "purpose": "impact_review"}
        )
        | changes
    )
    with pytest.raises(ValidationError):
        TypeAdapter(observations.ObservationInput).validate_python(body)


@pytest.mark.unit
def test_switched_off_the_shared_route_reads_an_observation_as_it_always_did(monkeypatch):
    """The journal must not change one answer of the older contract until it is switched on."""
    adapter = TypeAdapter(observations.ObservationInput)
    plain = {
        "tenant_id": str(uuid4()),
        "field_id": "f",
        "observable_id": "soil_moisture",
        "value": 21.5,
        "measured_at": "2026-12-30T08:00:00+03:00",
        "extension": {"kind": "register"},
    }
    monkeypatch.delenv("SAHOOL_EXTENSION_EVIDENCE", raising=False)
    before = adapter.validate_python({k: v for k, v in plain.items() if k != "extension"})
    assert adapter.validate_python(plain) == before
    monkeypatch.setenv("SAHOOL_EXTENSION_EVIDENCE", "1")
    with pytest.raises(ValidationError):
        adapter.validate_python(plain)
    command = envelope({"kind": "recommendation", "work_order_id": str(uuid4())})
    assert isinstance(adapter.validate_python(command), ExtensionRequest)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_recorded_comparison_is_current_only_while_it_recomputes_the_same(monkeypatch):
    impact = {"result": {"status": "complete", "matched_pairs": 1}}

    async def ask(answer):
        async def study(*_, calendar=None):
            assert calendar is None
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(execution_feedback, "_study", study)
        return await execution_feedback._still_as_recorded(
            None, person(), [], ("t", "f", "s"), {}, impact, datetime.now(UTC)
        )

    assert await ask(dict(impact["result"])) is True
    assert await ask(impact["result"] | {"matched_pairs": 2}) is False
    impact["result"] = {"owner_economics": {"task_bookings": [{"cost": "5.00"}]}}
    for cost, expected in (("5.00", True), ("6.00", False)):
        assert (
            await ask(
                {
                    "owner_economics": {
                        "task_bookings": [{"cost": cost, "booked_return_on_cost_pct": "1.0000"}]
                    }
                }
            )
            is expected
        )
    assert await ask(HTTPException(422, "report_field_mismatch")) is False
    assert await ask(ValueError("no reading")) is False
    # An outage says nothing about the records: it must not be shown as a changed study.
    with pytest.raises(HTTPException) as exc:
        await ask(HTTPException(503, "down"))
    assert exc.value.status_code == 503


@pytest.mark.unit
@pytest.mark.asyncio
async def test_owner_cohort_withholds_partial_membership_and_propagates_outages(monkeypatch):
    from unittest.mock import AsyncMock

    conn = AsyncMock()
    user, now = person(), datetime.now(UTC)
    scope = AsyncMock(return_value={"farm_id": "moved"})
    monkeypatch.setattr(execution_feedback, "_scope", scope)

    async def read():
        return await execution_feedback._owner_cohort(conn, user, "farm", "group", now)

    conn.fetch.return_value = [dict(field_id=f"f{i}", season_id="s") for i in range(101)]
    assert await read() is None
    scope.assert_not_awaited()
    conn.fetch.return_value.pop()
    assert await read() is None
    scope.assert_awaited_once_with(conn, user, "f0", "s")
    for status in (403, 404):
        scope.side_effect = HTTPException(status)
        assert await read() is None
    scope.side_effect = HTTPException(503)
    with pytest.raises(HTTPException) as error:
        await read()
    assert error.value.status_code == 503


@pytest.mark.unit
def test_only_the_named_farmer_may_withdraw_and_only_withdraw():
    events = [dict(kind="register", farmer_id="farmer", agronomist_id="engineer")]
    withdraw = dict(kind="consent", reviewer_id="reviewer", purpose="impact_review", grant=False)
    asked = ExtensionRequest.model_validate(envelope(withdraw)).extension
    granting = ExtensionRequest.model_validate(envelope(withdraw | dict(grant=True))).extension
    other = ExtensionRequest.model_validate(
        envelope(dict(kind="review", verdict="reviewed", reason="checked"))
    ).extension
    assert _may_withdraw(person("farmer"), events, asked)
    assert not _may_withdraw(person("farmer"), events, granting)
    assert not _may_withdraw(person("farmer"), events, other)
    assert not _may_withdraw(person("engineer"), events, asked)
    assert not _may_withdraw(person("farmer"), [], asked)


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
@pytest.mark.parametrize("include_bookings", [False, True])
async def test_extension_http_live(monkeypatch, include_bookings):
    import asyncpg

    tenant = str(uuid4())
    other = str(uuid4())
    suffix = uuid4().hex[:12]
    farm = "farm" + suffix
    f, c, third = "f" + suffix, "c" + suffix, "t" + suffix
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
        await db.execute(
            f"GRANT SELECT ON harvest_lots, farm_ledger_entries, task_expense_links, lab_samples, soil_lab_results TO {role}"
        )
        await db.execute(f"GRANT INSERT ON extension_events TO {role}")
        await db.execute(
            f"GRANT SELECT ON iot_devices,device_telemetry,scouting_pins,inspection_handoffs,"
            f"inspection_evidence_versions,scout_photo_evidence TO {role}"
        )
        await db.execute(
            "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'synthetic',$2,'Asia/Aden')",
            farm,
            tenant,
        )
        for actor in ["farmer", "engineer", "reviewer", "bystander"]:
            await db.execute(
                "INSERT INTO farm_access_grants(tenant_id,farm_id,user_id,granted_by) VALUES($1,$2,$3,'owner')",
                tenant,
                farm,
                actor,
            )
        for field in (f, c, third):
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
        from api.task_irrigation_observations import _probe_window

        reviewer = person("reviewer", tenant)
        async with platform_runtime.tenant_connection(reviewer, read_only=True) as restricted:
            assert not await restricted.fetchval(
                "SELECT true FROM farm_access_grants WHERE user_id='engineer'"
            )
            await _probe_window(
                restricted,
                reviewer,
                tenant,
                farm,
                f,
                f + "new",
                "engineer",
                datetime.now(UTC),
                True,
            )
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

            async def read(actor, status=200, t=tenant, target=f):
                r = await client.get(
                    "/api/v1/decision/impact",
                    params={"field_id": target, "extension_season_id": target + "new"},
                    headers={"actor": actor, "tenant": t},
                )
                assert r.status_code == status, (r.status_code, r.text)
                return r.json()

            def report(field, old):
                key = field + ("old" if old else "new")
                result = dict(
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
                )
                if not include_bookings:
                    result.update(
                        energy_kwh=100,
                        energy_ref="energy" + key,
                        grid_kg_co2e_per_kwh=0.4,
                        factor_ref="grid",
                    )
                return result

            assert (await read("owner"))["review_status"] == "unregistered"
            reg = body(
                0,
                "register",
                group_id="demo",
                trial_arm="C",
                farmer_id="farmer",
                lead_farmer=True,
                agronomist_id="engineer",
            )
            await post("engineer", reg, 403)
            await post("engineer", reg | {"expected_revision": 5}, 403)
            probe = body(0, "consent", reviewer_id="reviewer", purpose="impact_review", grant=False)

            async def asked_by_a_bystander():
                return [
                    (await post("bystander", probe | {"expected_revision": rev}, 409))["detail"]
                    for rev in (0, 1, 2)
                ]

            without_a_journal = await asked_by_a_bystander()
            a, b = await asyncio.gather(post("owner", reg), post("owner", reg))
            assert {a["replayed"], b["replayed"]} == {True, False}
            await post("owner", reg | {"expected_revision": 1}, 409)
            # Another worker of the same farm cannot tell that a journal exists now.
            assert await asked_by_a_bystander() == without_a_journal
            assert set(without_a_journal) == {"registration_required"}
            # Nor can someone else send the owner's event again and read its revision.
            assert (await post("bystander", reg, 409))["detail"] == "event_id_reused"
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
            await post(
                "engineer",
                body(3, "recommendation", work_order_id=str(wo), scouting_reason="extra"),
                409,
            )
            await post("engineer", body(3, "recommendation", work_order_id=str(wo)))
            response = body(
                4, "response", task_id=str(task), decision="accepted", reason="will scout"
            )
            current = await read("farmer")
            assert current["pending_task_id"] == str(task) and current["revision"] == 4
            assert current["pending_task_type"] == "scouting"
            assert current["reviewer_id"] == "reviewer" and "impact" not in current
            # The owner may end the consent, so they see who holds it. The agronomist does not.
            assert (await read("owner"))["reviewer_id"] == "reviewer"
            assert "reviewer_id" not in await read("engineer")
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
            # Both compared seasons are still running, then only one of them is.
            state = "UPDATE seasons SET status=$2 WHERE season_id=$1"
            for trial, control in (
                ("active", "active"),
                ("active", "closed"),
                ("closed", "active"),
            ):
                await db.execute(state, f + "new", trial)
                await db.execute(state, c + "new", control)
                refused = await post("engineer", after, 422)
                assert refused["detail"] == "compared_seasons_must_be_closed"
            await db.execute(state, c + "new", "closed")
            if include_bookings:
                # Owner metrics require a posted booking, and consent does not share the ledger.
                after["extension"]["owner_economics"] = True
                await post("engineer", after, 422)
                await db.execute(
                    """INSERT INTO farm_ledger_entries(entry_id,tenant_id,client_operation_id,
                        request_digest,entry_type,direction,payment_method,category,amount,
                        occurred_on,farm_id,field_id,season_id,task_id)
                       VALUES($1,$2,$1,repeat('a',64),'expense','outflow','cash','labor',25,
                              CURRENT_DATE,$3,$4,$5,$6)""",
                    str(uuid4()),
                    tenant,
                    farm,
                    f,
                    f + "new",
                    task,
                )
            await post("engineer", after)
            if include_bookings:
                economics = (await read("owner"))["impact"]["owner_economics"]
                (booking,) = economics["task_bookings"]
                assert booking["cost"] == "25.00" and booking["booked_margin"] is None
                assert not economics["causal_attribution"]
            data = await read("reviewer")
            assert "owner_economics" not in data["impact"]
            assert data["can_review"] and not (await read("engineer"))["can_review"]
            assert "reviewable_arm" not in data
            # Only the independent reviewer may see the attestation control.
            # Survey resolution itself has a separate PostgreSQL suite.
            from unittest.mock import AsyncMock

            with monkeypatch.context() as patch:
                patch.setattr(execution_feedback, "_exposure_current", AsyncMock(return_value=True))
                assert (await read("reviewer"))["reviewable_arm"] == "C"
                assert "reviewable_arm" not in await read("owner")
            assert data["impact"]["difference_in_differences"]["yield_kg_ha"] == 400
            assert data["impact"]["current"]["kg_per_m3"] is None
            assert "site-note" not in json.dumps(data) and "decision_reason" not in data
            review = body(7, "review", verdict="reviewed", reason="checked paired evidence")
            await post("engineer", review, 403)
            await db.execute("UPDATE field_tasks SET status='cancelled' WHERE task_id=$1", task)
            await post("reviewer", review, 409)
            # The finished comparison stays readable as recorded, marked, and not reviewable.
            changed = await read("reviewer")
            assert changed["impact"] == data["impact"]
            assert changed["impact_evidence_current"] is False and not changed["can_review"]
            await db.execute("UPDATE field_tasks SET status='completed' WHERE task_id=$1", task)
            await db.execute("UPDATE fields SET area_ha=3 WHERE field_id=$1", f)
            changed = await read("reviewer")
            assert changed["impact"] == data["impact"]
            assert changed["impact_evidence_current"] is False and not changed["can_review"]
            await post("reviewer", review, 409)
            await db.execute("UPDATE fields SET area_ha=2 WHERE field_id=$1", f)
            assert (await read("reviewer"))["impact_evidence_current"] is True
            for revision in (6, 8):  # nobody reviews from an outdated page
                refused = await post("reviewer", review | {"expected_revision": revision}, 409)
                assert refused["detail"] == "stale_revision"
            await post("reviewer", review)
            assert (await read("reviewer"))["review_status"] == "reviewed"
            withdrawal = dict(reviewer_id="reviewer", purpose="impact_review", grant=False)
            await post("engineer", body(8, "consent", **withdrawal), 403)
            # The farmer no longer has the farm. While the row filter is on, the database hides the
            # journal from them, so the owner ends the consent; otherwise they end it themselves.
            grant = (
                "UPDATE farm_access_grants SET is_active=$1 WHERE farm_id=$2 AND user_id='farmer'"
            )
            await db.execute(grant, False, farm)
            await post("farmer", body(8, "consent", **withdrawal), 404)
            monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "0")
            await read("farmer", 404)
            await post(
                "farmer",
                body(8, "response", task_id=str(task), decision="rejected", reason="left"),
                404,
            )
            # They can no longer read the revision, so taking the consent back does not ask for it.
            await post("farmer", body(0, "consent", **withdrawal))
            assert (await post("farmer", body(9, "consent", **withdrawal), 409))["detail"] == (
                "consent_not_found"
            )
            await read("reviewer", 403)
            monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
            await db.execute(grant, True, farm)
            again = dict(
                reviewer_id="reviewer",
                purpose="impact_review",
                grant=True,
                expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            )
            await post("owner", body(9, "consent", **again), 403)
            # Only a withdrawal may come from an outdated page.
            for revision in (8, 10):
                refused = await post("farmer", body(revision, "consent", **again), 409)
                assert refused["detail"] == "stale_revision"
            await post("farmer", body(9, "consent", **again))
            await read("reviewer")
            someone_else = withdrawal | {"reviewer_id": "bystander"}
            refused = await post("farmer", body(10, "consent", **someone_else), 409)
            assert refused["detail"] == "consent_not_found"
            await read("reviewer")
            await post("owner", body(10, "consent", **withdrawal))
            await read("reviewer", 403)
            assert (await read("owner"))["revision"] == 11
            await db.execute(
                "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'moved',$2,'Asia/Aden')",
                farm + "b",
                tenant,
            )
            await db.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", farm + "b", f)
            await read("owner", 404)
            await post("owner", reg, 404)
            await db.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", farm, f)
            # The second journal follows a season that is still running.
            await db.execute("UPDATE seasons SET status='active' WHERE season_id=$1", c + "new")
            await _check_reviewed_visit(db, tenant, c, third, post, read, report)
            await _check_seasonal_plan(db, tenant, third, post, read)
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


async def _check_seasonal_plan(db, tenant, field, post, read):
    sample = "soil-" + field
    await db.execute(
        """INSERT INTO lab_samples(sample_id,tenant_id,field_id,kind,sampled_on,
                   depth_cm_from,depth_cm_to,latitude,longitude,status,created_by)
           VALUES($1,$2,$3,'soil',CURRENT_DATE-1,0,20,15,44,'approved','lab')""",
        sample,
        tenant,
        field,
    )
    await db.execute(
        """INSERT INTO soil_lab_results(result_id,tenant_id,sample_id,analyte,value_json,
                   unit,method_code,quality_status,observed_at,approved_by,approved_at)
           VALUES($1,$2,$3,'phosphorus_mg_kg','5'::jsonb,'mg/kg','olsen',
                  'approved',now(),'reviewer',now())""",
        uuid4(),
        tenant,
        sample,
    )
    scope = dict(field_id=field, season_id=field + "new")
    await post(
        "owner",
        envelope(
            dict(
                kind="register",
                group_id="soil",
                farmer_id="farmer",
                lead_farmer=False,
                agronomist_id="engineer",
            ),
            **scope,
        ),
    )
    line = dict(
        nutrient_basis="N",
        supply_reference=sample,
        uptake_kg_per_t=25,
        soil_supply_kg_ha=20,
        fertilizer_grade_pct=40,
        use_efficiency=0.8,
    )
    budget = dict(crop="wheat", target_yield_t_ha=4, lines=[line])
    result = await post(
        "engineer",
        envelope(dict(kind="soil_plan", sample_id=sample, seasonal_budget=budget), 1, **scope),
    )
    plan = (await read("owner", target=field))["seasonal_plan"]
    assert plan == result["observation"]["seasonal_plan"]
    assert plan["advisory_only"] and plan["requires_agronomist_review"]
    assert "seasonal_plan" not in await read("farmer", target=field)
    await db.execute(
        "UPDATE seasons SET status='closed' WHERE tenant_id=$1 AND season_id=$2",
        tenant,
        field + "new",
    )
    assert "seasonal_plan" not in await read("owner", target=field)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_exposure_requires_current_grant_sensor_and_correct_arm(monkeypatch):
    from unittest.mock import AsyncMock

    from api import task_irrigation_observations as observations
    from api.execution_feedback import Review, _decide, _owner_cohort

    now = datetime.now(UTC)
    reviewer = person("reviewer")
    scope = (reviewer.tenant_id, "f", "s")
    events = [
        dict(kind="register", farmer_id="farmer", agronomist_id="engineer", trial_arm="C"),
        dict(
            kind="consent",
            grant=True,
            reviewer_id="reviewer",
            event_id="grant",
            expires_at=(now + timedelta(days=1)).isoformat(),
        ),
        dict(kind="sensor_coverage", covered=True),
        dict(kind="recommendation"),
        dict(kind="impact", event_id="impact"),
    ]
    for i, event in enumerate(events, 1):
        event.update(actor="engineer", revision=i)
    conn = AsyncMock()
    monkeypatch.setattr(execution_feedback, "_still_as_recorded", AsyncMock(return_value=True))
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(observations, "coverage_current", check)

    async def review(arm="C", ref="visit", verdict="reviewed"):
        cmd = Review(
            kind="review", verdict=verdict, reason="verified", exposure_arm=arm, exposure_ref=ref
        )
        return await _decide(conn, reviewer, scope, {}, events, cmd, now)

    for args in (("B",), ("C", None), (None, "visit"), ("C", "visit", "disputed")):
        with pytest.raises(HTTPException, match="current_exposure_evidence_required"):
            await review(*args)
    check.assert_not_awaited()
    for revision, valid in ((7, True), (3, False)):
        events[2]["revision"] = revision
        check.return_value = valid
        with pytest.raises(HTTPException, match="current_exposure_evidence_required"):
            await review()
    check.return_value = True
    result = await review()
    assert result["exposure_consent_id"] == "grant"
    conn.fetch.return_value = [dict(field_id="f", season_id="s")]
    events.append(dict(result, actor="reviewer"))
    monkeypatch.setattr(execution_feedback, "_scope", AsyncMock(return_value={"farm_id": "farm"}))
    monkeypatch.setattr(execution_feedback, "_history", AsyncMock(return_value=events))
    from core import impact_measurement

    monkeypatch.setattr(
        impact_measurement,
        "summarize_cohort",
        lambda journals, **kw: journals[0]["exposure_current"],
    )
    for grant, identity, expected in [
        (True, "grant", True),
        (False, "grant", False),
        (True, "renewed", False),
    ]:
        events[1].update(grant=grant, event_id=identity)
        assert await _owner_cohort(conn, person("owner", scope[0]), "farm", "g", now) is expected
