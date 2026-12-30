"""ADR-0058 — automatic irrigation holds and settles a well's water, live PostgreSQL.

Drives the REAL execute route (``POST /api/v1/dispatch-authorizations/{id}/execute``) and the REAL
as-applied producer over the REAL tables as a NOSUPERUSER/NOBYPASSRLS role. Only decision-service
is replaced (``Owner``), by the rules its ``create_execution_request`` enforces: one request per
authorization, exact replay by idempotency key, refusal outside the plan's window. Budgets are the
``cert-fixture:`` approved rows of ``test_aquifer_budget_live_pg.py``; no real aquifer share or
field measurement is certified here.

Requires (env): TEST_DATABASE_URL (restricted app role), TEST_DATABASE_ADMIN_URL (owner DSN,
seeding only), migrations through v316 applied. AQUIFER_BUDGET_CERTIFICATION_REQUIRED=1 turns
every skip into a failure.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import HTTPException
from test_aquifer_budget_live_pg import (
    _insert_budget,
    _scope,
    _seed_governed_path,
    _seed_tenant,
)
from test_manual_irrigation_reservation_live_pg import (
    APP_DSN,
    AQUIFER,
    AUTHORITY,
    HOUR,
    _approved_and_started,
    _balance,
    _budget,
    _confirm,
    _execution,
    _install,
    _record,
    _transition,
    _until_waiting,
    _user,
    manual_live,  # noqa: F401 — the fixture this module builds on
)

pytestmark = pytest.mark.integration

OTHER_AQUIFER = "cert-fixture:aquifer-automatic-other"
FLAG = "AUTOMATIC_IRRIGATION_RESERVATION_ENABLED"
MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)
AREA_HA = 2.0  # 30 mm over 2 ha is 600 m3
D = "e" * 64


class Owner:
    """decision-service as the platform sees it: the plan it approved and the one request."""

    def __init__(self, ctx, pool):
        self.ctx, self.pool = ctx, pool
        self.plans: dict[str, dict] = {}
        self.requests: dict[str, dict] = {}
        self.plan_reads = 0
        self.asked: list[tuple[str, list[str]]] = []
        self.before = None  # async hook, run before the owner decides
        self.reading = asyncio.Lock()
        self.one_at_a_time = True  # False when a test runs two executes at once
        self.lose_answer = False  # the request is created, the answer never arrives
        self.progress = "queued"  # where a stored request has got to, as a replay reports it

    def authorize(self, field, *, mm: float | None = 30, tenant=None, **plan) -> str:
        now = datetime.now(UTC)
        authorization = f"auth-{uuid4().hex[:12]}"
        self.plans[authorization] = {
            "authoritative": True,
            "tenant_id": str(tenant or self.ctx["tenant"]),
            "execution_plan_id": f"plan-{uuid4().hex[:12]}",
            "decision_id": f"dec-{uuid4().hex[:8]}",
            "dispatch_authorization_id": authorization,
            "operation_type": "irrigation",
            "planned_start": (now - HOUR).isoformat(),
            "planned_end": (now + 5 * HOUR).isoformat(),
            "field_id": field,
            "season_id": "season-1",
            "decided_at": now.isoformat(),
            "target_zone_ids": [field],
            "required_resources": [{"target_id": "valve-1"}],
            "constraints": {} if mm is None else {"max_irrigation_mm": mm},
            **plan,
        }
        return authorization

    async def get_execution_plan_state(self, plan_id, *, tenant_id=None):
        self.plan_reads += 1
        for authorization, plan in self.plans.items():
            if plan["execution_plan_id"] == plan_id and plan["tenant_id"] == tenant_id:
                request = self.requests.get(authorization)
                return {
                    "execution_request": request and {"execution_request_id": request["id"]}
                } | plan
        raise HTTPException(404, detail={"detail": "execution plan not found"})

    async def get_decision_agronomic_evidence(self, decision_id, *, tenant_id=None):
        """The stored decision, as the farm check reads it."""
        for plan in self.plans.values():
            if plan["decision_id"] == decision_id and plan["tenant_id"] == tenant_id:
                return {
                    "authoritative": True,
                    "tenant_id": tenant_id,
                    "decision": {"decision_id": decision_id, "field_id": plan["field_id"]},
                }
        raise HTTPException(404, detail={"detail": "decision not found"})

    async def create_execution_request(
        self, authorization, payload, *, tenant_id=None, requested_by=None
    ):
        # The reservation must be committed, and no connection held, when the owner is asked.
        idle = self.pool.get_idle_size() == self.pool.get_size()
        assert idle or not self.one_at_a_time, "a database connection is held during the owner call"
        async with self.reading:  # one admin connection, possibly two executes
            self.asked.append((authorization, await _states(self.ctx, authorization)))
        if self.before is not None:
            await self.before(payload)
        plan = self.plans.get(authorization)
        if plan is None or plan["tenant_id"] != tenant_id:
            raise HTTPException(404, detail={"detail": "dispatch authorization not found"})
        prior = self.requests.get(authorization)
        if prior is not None and prior["key"] == payload["idempotency_key"]:
            return self._answer(authorization, payload, requested_by, replay=True)
        if plan["planned_end"] and datetime.now(UTC) > datetime.fromisoformat(plan["planned_end"]):
            raise HTTPException(409, detail={"detail": "plan_expired"})
        if prior is not None:
            raise HTTPException(409, detail={"detail": "execution_request_already_exists"})
        self.requests[authorization] = {
            "id": f"exec-{uuid4().hex[:10]}",
            "key": payload["idempotency_key"],
        }
        if self.lose_answer:
            raise HTTPException(502, detail="decision-service timeout")
        return self._answer(authorization, payload, requested_by, replay=False)

    def _answer(self, authorization, payload, requested_by, *, replay):
        return {
            "authoritative": True,
            "persisted": True,
            "tenant_id": self.plans[authorization]["tenant_id"],
            "execution_request_id": self.requests[authorization]["id"],
            "dispatch_authorization_id": authorization,
            **{
                key: payload[key]
                for key in (
                    "execution_plan_id",
                    "decision_id",
                    "target_type",
                    "target_id",
                    "operation_type",
                )
            },
            "execution_state": self.progress,
            "requested_by": requested_by,
            "requested_at": datetime.now(UTC).isoformat(),
            "replay": replay,
        }


@pytest.fixture
async def auto(manual_live, monkeypatch):  # noqa: F811
    ctx = manual_live
    from api import decision_service_client, platform_runtime
    from api.routers import decision_review

    monkeypatch.setenv(FLAG, "true")
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", ctx["pool"])
    owner = Owner(ctx, ctx["pool"])
    # A router that takes these by name on its first import must take the real ones: patched ones
    # would stay in it for every test file that runs after this one.
    importlib.import_module("api.routers.irrigation_engineering")
    for name in (
        "get_execution_plan_state",
        "get_decision_agronomic_evidence",
        "create_execution_request",
    ):
        monkeypatch.setattr(decision_service_client, name, getattr(owner, name))
    ctx["dry"] = f"aq-dry-{uuid4()}"  # a field with no well (and no governed path)
    for key in ("f1", "f2", "dry"):
        await ctx["admin"].execute(
            "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, area_ha,"
            " irrigation_efficiency_pct) VALUES ($1, $1, $2, 15.3, 44.2, 'wheat', $3, 80)",
            ctx[key],
            ctx["tenant"],
            AREA_HA,
        )
    ctx["owner"], ctx["route"] = owner, decision_review
    return ctx


def _request(ctx, authorization, *, key="k1", command="open_valve", **over):
    plan = ctx["owner"].plans[authorization]
    wire = {"execution_plan_id": plan["execution_plan_id"], "duration_sec": 900, "amount_mm": 1}
    body = {
        "dispatch_authorization_id": authorization,
        "execution_plan_id": plan["execution_plan_id"],
        "decision_id": plan["decision_id"],
        "target_type": "equipment",
        "target_id": "valve-1",
        "operation_type": plan["operation_type"],
        "command_payload": {"device_id": "valve-1", "command": command, "payload": wire},
        "idempotency_key": key,
    }
    return ctx["route"].ExecutionRequest(**(body | over))


async def _execute(ctx, authorization, *, user=None, **kw):
    return await ctx["route"].create_authorized_execution_request(
        authorization, _request(ctx, authorization, **kw), user=user or _user(ctx)
    )


async def _refused(ctx, authorization, **kw) -> tuple[int, str]:
    with pytest.raises(HTTPException) as err:
        await _execute(ctx, authorization, **kw)
    detail = err.value.detail
    ctx["said"] = detail
    while isinstance(detail, dict):
        detail = detail["code"] if "code" in detail else detail["detail"]
    return err.value.status_code, detail


async def _rows(ctx, authorization):
    await _scope(ctx["admin"], ctx["tenant"])
    return await ctx["admin"].fetch(
        "SELECT * FROM irrigation_resource_reservations WHERE tenant_id=$1 AND"
        " execution_ref_type='execution_request' AND execution_ref_id=$2"
        " ORDER BY created_at, reservation_id",
        ctx["tenant"],
        authorization,
    )


async def _states(ctx, authorization):
    return [row["state"] for row in await _rows(ctx, authorization)]


async def _plan_of(ctx, authorization, *, actuator="act-1"):
    """The as-applied producer's plan of the same dispatch, as the settlement sweep builds it."""
    from api import canonical_as_applied_irrigation as aa
    from api import irrigation_closed_loop_runtime as rt

    plan = ctx["owner"].plans[authorization]
    return aa.build_authorized_irrigation_plan(
        tenant_id=str(ctx["tenant"]),
        field_id=plan["field_id"],
        season_id="season-1",
        machine_id=str(uuid4()),
        controller_id=rt.actuator_controller_uuid(str(ctx["tenant"]), actuator),
        decision_id=plan["decision_id"],
        authorization_id=authorization,
        execution_plan_id=plan["execution_plan_id"],
        planned_start_at=datetime.fromisoformat(plan["planned_start"]),
        planned_end_at=datetime.fromisoformat(plan["planned_end"]),
        planned_depth_mm=30,
        planned_volume_m3=600,
        planned_area_ha=AREA_HA,
        irrigation_capability_digest=D,
        commissioning_certification_digest=D,
        decision_content_digest=D,
        application_profile=aa.PROFILE_FIXED_BLOCK_VALVE,
    )


class Run:
    """One dispatched valve run and the device evidence actuator-service would have written."""

    def __init__(self, ctx, authorization):
        self.ctx, self.authorization = ctx, authorization
        self.actuator = f"act-{uuid4().hex[:8]}"
        self.meter = f"wm-{uuid4().hex[:8]}"
        self.opened = datetime.now(UTC) - 20 * MINUTE
        self.closed = self.opened + 15 * MINUTE

    async def start(self, state="device_acked", *, close=True):
        admin, field = self.ctx["admin"], self.ctx["owner"].plans[self.authorization]["field_id"]
        for device, kind, meta in (
            (self.actuator, "actuator", {}),
            (self.meter, "water_meter", {"measures_actuator": self.actuator}),
        ):
            await admin.execute(
                "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, metadata)"
                " VALUES ($1, $2, $1, $3, $4, $5::jsonb)",
                device,
                self.ctx["tenant"],
                kind,
                field,
                json.dumps(meta),
            )
        self.open_id = await self.command("open_valve", self.opened, state)
        self.close_id = await self.command("close", self.closed, "device_acked") if close else None
        self.plan = await _plan_of(self.ctx, self.authorization, actuator=self.actuator)
        return self

    async def command(self, verb, at, state):
        state, _, reason = state.partition(":")
        command_id = f"cmd-{uuid4().hex[:12]}"
        plan_id = self.ctx["owner"].plans[self.authorization]["execution_plan_id"]
        inserted = state if state in ("queued", "publish_failed", "simulated") else "published"
        await self.ctx["admin"].execute(
            "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
            " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline,"
            " delivery_reason) VALUES ($1, $2, $3, $4::jsonb, 'x', 'decision_dispatch', $5, $6,"
            " $7::timestamptz, $7::timestamptz, $7::timestamptz + interval '2 minutes', $8)",
            self.ctx["tenant"],
            self.actuator,
            verb,
            json.dumps({"execution_plan_id": plan_id, "duration_sec": 900}),
            command_id,
            inserted,
            at,
            reason or None,
        )
        if state != inserted:
            await self.ctx["admin"].execute(
                "UPDATE device_commands_log SET delivery_state=$2,"
                " device_acked_at=CASE WHEN $2='device_acked' THEN $3::timestamptz END,"
                " device_rejected_at=CASE WHEN $2='device_rejected' THEN $3::timestamptz END,"
                " expired_at=CASE WHEN $2='expired' THEN $3::timestamptz END WHERE command_id=$1",
                command_id,
                state,
                at,
            )
        return command_id

    async def metered(self, volume_m3: float, *, end: bool = True):
        readings = (
            (1000.0, self.opened - MINUTE),
            (1000.0 + volume_m3, self.closed + MINUTE),
        )
        for value, at in readings if end else readings[:1]:
            await self.ctx["admin"].execute(
                "INSERT INTO device_telemetry (tenant_id, device_id, sensor_type, value, unit,"
                " recorded_at) VALUES ($1, $2, 'water_meter_total', $3, 'm3', $4)",
                self.ctx["tenant"],
                self.meter,
                value,
                at,
            )

    async def record(self, now=None):
        from api.irrigation_closed_loop_runtime import record_automatic_irrigation_as_applied
        from api.platform_runtime import tenant_connection

        async with tenant_connection(_user(self.ctx)) as conn:
            return await record_automatic_irrigation_as_applied(
                conn,
                plan=self.plan,
                actuator_device_id=self.actuator,
                open_command_id=self.open_id,
                close_command_id=self.close_id,
                now=now,
            )


async def _dispatched(ctx, field="f1", **kw) -> str:
    authorization = ctx["owner"].authorize(ctx[field], **kw)
    await _execute(ctx, authorization)
    return authorization


# ── reserve before the owner is asked ───────────────────────────────────────────────────────
async def test_an_open_on_a_well_field_is_asked_only_with_its_committed_reservation(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    out = await _execute(ctx, authorization)
    held = out["water_reservation"]
    # Volume and window are the plan's (30 mm x 2 ha), not the body's 1 mm / 900 s.
    assert Decimal("600") <= Decimal(held["reserved_m3"]) < Decimal("601")
    assert held["reserved_until"] == ctx["owner"].plans[authorization]["planned_end"]
    assert held["reused"] is False and out["state"] == "queued"
    ((asked, states),) = ctx["owner"].asked
    assert asked == authorization and states == ["reserved", "reserved"]  # source and valve
    used, unsettled, _ = await _balance(ctx)
    assert used == 0 and round(unsettled, 3) == Decimal(held["reserved_m3"])


async def test_flag_off_is_todays_path_no_plan_read_no_row_no_field(auto, monkeypatch):
    ctx = auto
    monkeypatch.setenv(FLAG, "false")
    authorization = ctx["owner"].authorize(ctx["f1"], mm=None)  # nothing reservable, no budget
    out = await _execute(ctx, authorization)
    assert set(out) == {
        "correlation_id",
        "execution_request_id",
        "dispatch_authorization_id",
        "execution_plan_id",
        "decision_id",
        "target_type",
        "target_id",
        "operation_type",
        "state",
        "replay",
        "requested_at",
    }
    assert ctx["owner"].plan_reads == 0 and await _rows(ctx, authorization) == []


async def test_a_field_without_a_well_is_requested_exactly_as_before(auto):
    ctx = auto
    authorization = ctx["owner"].authorize(ctx["dry"], mm=None, planned_end=None)
    canal = await ctx["admin"].fetchval(
        "INSERT INTO irrigation_water_sources (tenant_id, project_id, source_type, name)"
        " VALUES ($1, $2, 'canal', 'cert-canal') RETURNING id",
        ctx["tenant"],
        ctx["project"],
    )
    await _assign(ctx, "dry", canal)
    unknown = ctx["owner"].authorize(ctx["dry"], target_zone_ids=["UNKNOWN"])
    assert await _refused(ctx, unknown) == (409, "target_zone_mismatch")
    assert ctx["owner"].asked == [] and await _rows(ctx, unknown) == []
    out = await _execute(ctx, authorization)
    assert "water_reservation" not in out and await _rows(ctx, authorization) == []


async def test_a_field_with_no_recorded_source_opens_and_its_record_says_so(auto, monkeypatch):
    """Served as before, but never silently: nothing says it does not draw on a well."""
    ctx = auto
    mark = "WATER_SOURCE_NOT_ON_RECORD"
    authorization = ctx["owner"].authorize(ctx["dry"], mm=None, planned_end=None)
    out = await _execute(ctx, authorization)
    assert out["state"] == "queued" and await _rows(ctx, authorization) == []
    assert out["water_reservation"] == {"reservation_held": False, "flags": [mark]}
    limits = (
        "SELECT limitations FROM canonical_as_applied_irrigation_truths WHERE tenant_id = $1"
        " AND snapshot ->> 'field_id' = $2 ORDER BY created_at DESC LIMIT 1"
    )
    for flag, marked in (("true", True), ("false", False)):
        monkeypatch.setenv(FLAG, flag)
        run = await Run(ctx, await _dispatched(ctx, "dry")).start()
        await run.metered(10)
        assert "water_reservation" not in await run.record()
        listed = json.loads(await ctx["admin"].fetchval(limits, ctx["tenant"], ctx["dry"]))
        assert (mark in listed) is marked, listed


@pytest.mark.parametrize("command", ["close", "close_valve", "stop", "stop_irrigation", " OFF "])
async def test_a_close_touches_neither_the_plan_nor_the_database(auto, monkeypatch, command):
    ctx = auto
    from api import platform_runtime

    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    authorization = ctx["owner"].authorize(ctx["f1"])  # a well field without any budget
    assert (await _execute(ctx, authorization, command=command))["state"] == "queued"
    assert ctx["owner"].plan_reads == 0


async def test_a_decoy_close_beside_an_open_is_an_open(auto):
    ctx = auto
    authorization = ctx["owner"].authorize(ctx["f1"])
    payload = _request(ctx, authorization).command_payload
    payload = {**payload, "command": "close", "payload": {**payload["payload"], "cmd": "open"}}
    assert await _refused(ctx, authorization, command_payload=payload) == (
        409,
        "AQUIFER_APPROVED_BUDGET_REQUIRED",
    )
    assert ctx["owner"].asked == []


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        ({"mm": None}, "AQUIFER_PLANNED_VOLUME_UNPROVEN"),
        ({"constraints": {"max_irrigation_mm": True}}, "AQUIFER_PLANNED_VOLUME_UNPROVEN"),
        ({"constraints": {"max_duration_sec": 900}}, "AQUIFER_PLANNED_VOLUME_UNPROVEN"),
        ({"planned_end": None}, "EXECUTION_WINDOW_UNBOUNDED"),
        ({"planned_end": "2026-01-01T00:00:00+00:00"}, "EXECUTION_WINDOW_EXPIRED"),
        ({"field_id": None, "target_zone_ids": ["nowhere"]}, "AQUIFER_TARGET_FIELD_UNRESOLVED"),
        ({"field_id": None, "target_zone_ids": []}, "AQUIFER_TARGET_FIELD_UNRESOLVED"),
    ],
)
async def test_what_the_plan_does_not_prove_is_a_named_refusal(auto, plan, expected):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"], **plan)
    assert await _refused(ctx, authorization) == (409, expected)
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_missing_quota_target_area_or_settlement_migration_refuses_the_open(
    auto, monkeypatch
):
    ctx = auto
    admin, owner = ctx["admin"], ctx["owner"]
    from api import irrigation_automatic_reservation as mod

    authorization = owner.authorize(ctx["f1"])
    assert await _refused(ctx, authorization) == (409, "AQUIFER_APPROVED_BUDGET_REQUIRED")
    await _budget(ctx, "2500")
    await admin.execute("UPDATE fields SET area_ha=NULL WHERE field_id=$1", ctx["f1"])
    assert await _refused(ctx, authorization) == (409, "AQUIFER_FIELD_AREA_UNPROVEN")
    await admin.execute("UPDATE fields SET area_ha=2 WHERE field_id=$1", ctx["f1"])
    await admin.execute(
        "UPDATE irrigation_target_bindings SET valid_to=now() - interval '1 minute'"
        " WHERE tenant_id=$1 AND target_id=$2",
        ctx["tenant"],
        ctx["f1"],
    )
    assert await _refused(ctx, authorization) == (
        409,
        "AQUIFER_AUTOMATIC_HYDRAULIC_TARGET_UNBOUND",
    )
    monkeypatch.setattr(mod, "_SCHEMA_READY_SQL", "SELECT false")
    assert await _refused(ctx, authorization) == (
        409,
        "AQUIFER_RESERVATION_SCHEMA_V298_V316_REQUIRED",
    )
    assert owner.asked == [] and await _rows(ctx, authorization) == []
    dry = owner.authorize(ctx["dry"])  # the same database still serves a field with no well
    assert (await _execute(ctx, dry))["state"] == "queued"


async def test_an_older_owner_or_another_plan_is_refused_before_any_command(auto):
    ctx = auto
    await _budget(ctx, "2500")
    owner = ctx["owner"]
    old, other = owner.authorize(ctx["f1"]), owner.authorize(ctx["f1"])
    borrowed = owner.plans[other]["execution_plan_id"]
    assert await _refused(ctx, old, execution_plan_id=borrowed) == (
        409,
        "execution_plan_id_mismatch",
    )
    del owner.plans[old]["constraints"]
    assert await _refused(ctx, old) == (503, "AQUIFER_PLAN_STATE_INCOMPLETE")
    assert owner.asked == []


async def test_another_decisions_plan_holds_no_water_and_names_nothing(auto):
    """A caller's rights are asked for the decision it names. The plan it names must be that
    decision's, before a refusal can tell what the plan's field holds."""
    ctx = auto
    await _budget(ctx, "2500")
    owner = ctx["owner"]
    held, other = owner.authorize(ctx["f1"]), owner.authorize(ctx["f1"])
    await _execute(ctx, held)
    asked = len(owner.asked)
    for authorization, field in ((other, "f1"), (owner.authorize(ctx["f2"]), "f2")):
        mine = owner.plans[held]["decision_id"]
        said = await _refused(ctx, authorization, decision_id=mine)
        assert said == (409, "decision_id_mismatch"), field
        assert ctx["said"] == "decision_id_mismatch"
        assert await _rows(ctx, authorization) == []
    assert len(owner.asked) == asked


async def test_another_decision_is_refused_before_a_request_is_replayed(auto):
    """The authorization has its request already, so a replay reserves nothing: the plan must still
    be the named decision's before the owner is asked anything about it."""
    ctx = auto
    await _budget(ctx, "2500")
    owner = ctx["owner"]
    held, other = owner.authorize(ctx["f1"]), owner.authorize(ctx["f2"])
    await _execute(ctx, held)
    before, asked = await _rows(ctx, held), len(owner.asked)
    another = owner.plans[other]["decision_id"]
    assert await _refused(ctx, held, decision_id=another) == (409, "decision_id_mismatch")
    assert len(owner.asked) == asked, "the owner was asked to replay another decision's request"
    assert await _rows(ctx, held) == before
    assert (await _execute(ctx, held))["replay"] is True


async def test_an_owner_that_does_not_name_the_decision_is_an_incomplete_owner(auto):
    ctx = auto
    await _budget(ctx, "2500")
    owner = ctx["owner"]
    authorization = owner.authorize(ctx["f1"])
    request = _request(ctx, authorization)
    del owner.plans[authorization]["decision_id"]
    with pytest.raises(HTTPException) as err:
        await ctx["route"].create_authorized_execution_request(
            authorization, request, user=_user(ctx)
        )
    assert err.value.status_code == 503, err.value.detail
    assert "AQUIFER_PLAN_STATE_INCOMPLETE" in str(err.value.detail)
    assert owner.asked == [] and await _rows(ctx, authorization) == []


async def test_a_command_that_does_not_name_its_plan_could_never_be_settled(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    payload = {"device_id": "valve-1", "command": "open", "payload": {"duration_sec": 900}}
    assert await _refused(ctx, authorization, command_payload=payload) == (
        409,
        "AQUIFER_COMMAND_NOT_BOUND_TO_PLAN",
    )
    assert await _rows(ctx, authorization) == []


async def test_a_zone_plan_resolves_its_field_from_the_owner_records(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(None, target_zone_ids=[ctx["f1"]])
    assert (await _execute(ctx, authorization))["water_reservation"]["reused"] is False


async def test_a_zone_refusal_does_not_change_an_existing_hold(auto):
    ctx = auto
    await _budget(ctx, "2500")
    previous = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, previous)
    before = await _rows(ctx, previous)
    assert len(before) == 2
    mixed = ctx["owner"].authorize(ctx["f1"], target_zone_ids=[ctx["f1"], "zone-1"])
    assert await _refused(ctx, mixed) == (409, "target_zone_mismatch")
    assert await _rows(ctx, mixed) == [] and await _rows(ctx, previous) == before
    assert len(ctx["owner"].asked) == 1


@pytest.mark.parametrize("field", ["f1", "dry"])
@pytest.mark.parametrize("zones", [None, ["zone-1"], ["المنطقة الشمالية"]])
async def test_a_person_can_always_be_sent_to_stop_an_irrigation(auto, field, zones):
    """On a well or a canal, for a field or a part of it: a stop takes no water and waits for none."""
    ctx = auto
    named = {} if zones is None else {"target_zone_ids": zones}
    authorization = ctx["owner"].authorize(ctx[field], **named)
    kw = {"target_type": "task", "command_payload": {"command": "close_valve"}}
    if zones:
        kw["command_payload"]["zone_id"] = zones[0]
    assert (await _execute(ctx, authorization, **kw))["state"] == "queued"
    assert ctx["owner"].plan_reads == int(zones == ["المنطقة الشمالية"])
    assert await _rows(ctx, authorization) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"zone_id": "South block"},
        {"payload": {"cmd": "open"}},
        {"notes": "start afterwards"},
    ],
)
async def test_an_unproven_stop_never_bypasses_the_well_check(auto, extra):
    ctx = auto
    zone = "North block"
    authorization = ctx["owner"].authorize(ctx["f1"], target_zone_ids=[zone])
    payload = {"command": "close_valve", "zone_id": zone, **extra}
    status, reason = await _refused(ctx, authorization, target_type="task", command_payload=payload)
    assert status == 409 and reason.startswith("AQUIFER_")
    assert ctx["owner"].plan_reads == 1
    assert ctx["owner"].asked == []
    assert await _rows(ctx, authorization) == []


async def test_a_person_can_be_sent_to_open_a_part_of_a_canal_field(auto):
    """No well, so no quota to hold: the person's task needs no reservation."""
    ctx = auto
    authorization = ctx["owner"].authorize(ctx["dry"], target_zone_ids=["zone-1"])
    kw = {"target_type": "task", "command_payload": {"command": "open_valve"}}
    assert (await _execute(ctx, authorization, **kw))["state"] == "queued"
    assert await _rows(ctx, authorization) == []


@pytest.mark.parametrize(
    ("operation", "outcome"),
    [
        ("irrigation", "AQUIFER_TASK_IRRIGATION_USES_MANUAL_PATH"),
        ("manual_irrigation", None),
        ("inspection", None),
    ],
)
async def test_only_an_irrigation_task_on_a_well_field_is_sent_to_the_manual_path(
    auto, operation, outcome
):
    ctx = auto
    authorization = ctx["owner"].authorize(ctx["f1"], operation_type=operation)
    kw = {"target_type": "task", "command_payload": {}}
    if outcome:
        assert await _refused(ctx, authorization, **kw) == (409, outcome)
        assert ctx["owner"].asked == []
    else:
        assert (await _execute(ctx, authorization, **kw))["state"] == "queued"


def _sign(ctx, field, *, target, planned, area=50, **terms) -> str:
    """A sealed run of ADR-0060, as the owner returns its approved plan."""
    owner = ctx["owner"]
    authorization = owner.authorize(ctx[field], mm=None)
    plan = owner.plans[authorization]
    plan |= {
        "operation_type": "automatic_irrigation",
        "bound": True,
        "review_state": "approved",
        "target_zone_ids": [],
        "constraints": {
            "schema_version": "automatic-irrigation-source/v1",
            "tenant_id": plan["tenant_id"],
            "field_id": plan["field_id"],
            "season_id": plan["season_id"],
            "actuator_device_id": "valve-1",
            "irrigated_area_ha": area,
            "valid_from": plan["planned_start"],
            "valid_until": plan["planned_end"],
            "opening_count": 9,
            "proven_flow_m3_h": 240,
            "target_volume_m3": target,
            "planned_volume_m3": planned,
            **terms,
        },
    }
    return authorization


async def _areas(ctx, area, *fields):
    for field in fields:
        await ctx["admin"].execute(
            "UPDATE fields SET area_ha=$2 WHERE field_id=$1", ctx[field], area
        )


async def _held_m3(ctx, authorization) -> list[Decimal]:
    """What each of the run's reservation rows holds over its window."""
    return [
        row["reserved_flow_m3h"]
        * Decimal((row["active_interval"].upper - row["active_interval"].lower).total_seconds())
        / 3600
        for row in await _rows(ctx, authorization)
    ]


async def test_two_signed_runs_hold_their_approved_volumes_once_each(auto):
    """Two 50 ha pivots, several openings each: one hold per run, of the target and not of what
    whole-second openings deliver; repeating the execute holds nothing more."""
    ctx = auto
    await _areas(ctx, 50, "f1", "f2")
    await _budget(ctx, "1100")
    first = _sign(ctx, "f1", target=500, planned=499.2)
    second = _sign(ctx, "f2", target=500, planned=499.2)
    for authorization in (first, second, first):
        await _execute(ctx, authorization)
    for authorization in (first, second):
        held = await _held_m3(ctx, authorization)
        assert len(held) == 2 and all(500 <= m3 < Decimal("500.01") for m3 in held)
    third = _sign(ctx, "dry", target=500, planned=499.2)
    ctx["owner"].plans[third]["field_id"] = ctx["f1"]  # the same field again: no second dose
    ctx["owner"].plans[third]["constraints"]["field_id"] = ctx["f1"]
    assert await _refused(ctx, third) == (409, "AQUIFER_FIELD_WATER_ALREADY_HELD")
    assert len(ctx["owner"].requests) == 2


async def test_the_pump_carries_the_valves_that_are_open_not_their_average(auto):
    """500 m3 over six hours are 84 m3/h, and each open valve passes 2,000 of the pump's 3,600."""
    ctx = auto
    await _areas(ctx, 50, "f1", "f2")
    await _budget(ctx, "1100")
    alone = _sign(ctx, "f1", target=500, planned=499.2, proven_flow_m3_h=3600.1)
    assert await _refused(ctx, alone) == (409, "CONCURRENT_LOAD_EXCEEDED")
    first = _sign(ctx, "f1", target=500, planned=499.2, proven_flow_m3_h=2000)
    await _execute(ctx, first)
    both = _sign(ctx, "f2", target=500, planned=499.2, proven_flow_m3_h=1600.5)
    assert await _refused(ctx, both) == (409, "CONCURRENT_LOAD_EXCEEDED")
    assert await _rows(ctx, both) == []
    # The well still holds each run's volume and nothing more, so both volumes fit together.
    fits = _sign(ctx, "f2", target=500, planned=499.2, proven_flow_m3_h=1600)
    await _execute(ctx, fits)
    for authorization in (first, fits):
        assert all(500 <= m3 < Decimal("500.01") for m3 in await _held_m3(ctx, authorization))


async def test_a_run_that_is_active_or_held_again_still_loads_the_pump(auto):
    ctx = auto
    await _areas(ctx, 50, "f1", "f2")
    await _budget(ctx, "100000")
    first = _sign(ctx, "f1", target=500, planned=499.2, proven_flow_m3_h=2000)
    asked = []

    async def refuse_once(_):
        asked.append(1)
        if len(asked) == 1:
            raise HTTPException(409, detail={"detail": "field_season_lifecycle_closed"})

    ctx["owner"].before = refuse_once
    await _refused(ctx, first)
    await _execute(ctx, first)
    assert sorted(await _states(ctx, first)) == ["cancelled", "cancelled", "reserved", "reserved"]
    over = _sign(ctx, "f2", target=500, planned=499.2, proven_flow_m3_h=1601)
    assert await _refused(ctx, over) == (409, "CONCURRENT_LOAD_EXCEEDED")
    await ctx["admin"].execute(
        "UPDATE irrigation_resource_reservations SET state = 'active', activated_at = now()"
        " WHERE tenant_id = $1 AND execution_ref_id = $2 AND state = 'reserved'",
        ctx["tenant"],
        first,
    )
    assert await _refused(ctx, over) == (409, "CONCURRENT_LOAD_EXCEEDED")
    await _execute(ctx, _sign(ctx, "f2", target=500, planned=499.2, proven_flow_m3_h=1600))


async def test_an_ordinary_plan_sees_the_open_valve_of_a_signed_run(auto):
    ctx = auto
    await _areas(ctx, 50, "f1", "f2")
    await _budget(ctx, "100000")
    await _execute(ctx, _sign(ctx, "f1", target=500, planned=499.2, proven_flow_m3_h=3400))
    # 30 mm on 50 ha over six hours: 2,500 m3/h.
    assert await _refused(ctx, ctx["owner"].authorize(ctx["f2"])) == (
        409,
        "CONCURRENT_LOAD_EXCEEDED",
    )
    small = ctx["owner"].authorize(ctx["f2"], mm=1)
    assert (await _execute(ctx, small))["state"] == "queued"


async def test_a_share_below_the_signed_target_refuses_even_if_the_openings_would_fit(auto):
    ctx = auto
    await _areas(ctx, 50, "f1")
    await _budget(ctx, "499.5")
    authorization = _sign(ctx, "f1", target=500, planned=499.2)
    assert await _refused(ctx, authorization) == (409, "PERIOD_VOLUME_EXCEEDED")
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"max_irrigation_mm": 30}, "AQUIFER_MIXED_PLAN_CONTRACTS"),
        ({"actuator_device_id": "valve-2"}, "AQUIFER_SIGNED_SCOPE_MISMATCH"),
        ({"season_id": "season-2"}, "AQUIFER_SIGNED_SCOPE_MISMATCH"),
        ({"irrigated_area_ha": 49.99}, "AQUIFER_SIGNED_AREA_MISMATCH"),
        ({"planned_volume_m3": 501}, "AQUIFER_PLANNED_VOLUME_UNPROVEN"),
        ({"proven_flow_m3_h": None}, "AQUIFER_PLANNED_VOLUME_UNPROVEN"),
        ({"proven_flow_m3_h": 0}, "AQUIFER_PLANNED_VOLUME_UNPROVEN"),
    ],
)
async def test_a_signed_run_that_is_not_this_one_holds_no_water(auto, over, code):
    ctx = auto
    await _areas(ctx, 50, "f1")
    await _budget(ctx, "1100")
    authorization = _sign(ctx, "f1", **{"target": 500, "planned": 499.2} | over)
    assert await _refused(ctx, authorization) == (409, code)
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_a_changed_area_stops_a_retry_but_not_the_answer_of_a_run_that_started(auto):
    ctx = auto
    await _areas(ctx, 50, "f1")
    await _budget(ctx, "1100")
    authorization = _sign(ctx, "f1", target=500, planned=499.2)
    await _owner_says(ctx, 503, "decision-service timeout")
    assert (await _refused(ctx, authorization))[0] == 503
    ctx["owner"].before = None
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    await _areas(ctx, 40, "f1")
    # Nothing was requested yet: the held dose no longer belongs to this field.
    assert await _refused(ctx, authorization) == (409, "AQUIFER_SIGNED_AREA_MISMATCH")
    assert ctx["owner"].requests == {}
    await _areas(ctx, 50, "f1")
    await _execute(ctx, authorization)
    run = await Run(ctx, authorization).start()
    await run.metered(480)
    await run.record()
    await _areas(ctx, 40, "f1")
    out = await _execute(ctx, authorization)
    assert out["replay"] is True
    assert (await _balance(ctx))[0] == 480


@pytest.mark.parametrize("change", ["area", "approval"])
async def test_after_its_window_a_signed_run_returns_its_water_whatever_changed(
    auto, monkeypatch, change
):
    """An unknown answer, then a new area or a withdrawn approval: nothing can open any more."""
    from api import irrigation_automatic_reservation as mod

    ctx = auto
    await _areas(ctx, 50, "f1")
    await _budget(ctx, "1100")
    authorization = _sign(ctx, "f1", target=0.05, planned=0.05)
    plan = ctx["owner"].plans[authorization]
    plan["planned_end"] = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    plan["constraints"]["valid_until"] = plan["planned_end"]
    await _owner_says(ctx, 503, "decision-service timeout")
    assert (await _refused(ctx, authorization))[0] == 503
    ctx["owner"].before = None
    if change == "area":
        await _areas(ctx, 40, "f1")
        refusal = "AQUIFER_SIGNED_AREA_MISMATCH"
    else:
        plan["review_state"] = "withdrawn"
        refusal = "AQUIFER_SIGNED_APPROVAL_REQUIRED"
    assert await _refused(ctx, authorization) == (409, refusal)
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    await asyncio.sleep(2.2)
    # Just past the end the owner's clock may still be inside the window: still checked.
    assert await _refused(ctx, authorization) == (409, refusal)
    monkeypatch.setattr(mod, "_PLAN_CLOCK_SKEW", timedelta(0))
    assert await _refused(ctx, authorization) == (409, "plan_expired")
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]
    assert ctx["owner"].requests == {}


def _platform_reads(monkeypatch, first) -> list[datetime]:
    """Freeze the reservation's clock at the last time in the returned list."""
    from api import irrigation_automatic_reservation as mod

    reads = [first]

    class IsDatetime(type(datetime)):
        def __instancecheck__(cls, value):
            return isinstance(value, datetime)

    class Clock(datetime, metaclass=IsDatetime):
        @classmethod
        def now(cls, tz=None):
            return reads[-1]

    monkeypatch.setattr(mod, "datetime", Clock)
    return reads


@pytest.mark.parametrize("change", ["area", "well"])
async def test_a_retry_is_checked_while_a_slow_owner_clock_is_inside_the_window(
    auto, monkeypatch, change
):
    """The platform reads 0 to 60 s past the end; the owner, 60 s behind, would still accept."""
    ctx = auto
    await _areas(ctx, 50, "f1")
    await _budget(ctx, "1100")
    if change == "area":
        authorization = _sign(ctx, "f1", target=0.05, planned=0.05)
        plan = ctx["owner"].plans[authorization]
        ends = datetime.fromisoformat(plan["planned_end"])
        refusal = "AQUIFER_SIGNED_AREA_MISMATCH"
    else:
        ends = datetime.now(UTC) + timedelta(minutes=10)
        authorization = ctx["owner"].authorize(ctx["f1"], mm=0.05, planned_end=ends.isoformat())
        refusal = "AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION"
    await _owner_says(ctx, 503, "decision-service timeout")
    assert (await _refused(ctx, authorization))[0] == 503
    if change == "area":
        await _areas(ctx, 40, "f1")
    else:
        await _reassign(ctx, datetime.now(UTC))
    asked = len(ctx["owner"].asked)
    reads = _platform_reads(monkeypatch, ends)
    for late in (-1, 0, 0.000001, 1, 59, 60):
        reads.append(ends + timedelta(seconds=late))
        assert await _refused(ctx, authorization) == (409, refusal), late
    assert len(ctx["owner"].asked) == asked
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    # One moment later no clock is inside the window: the owner is asked and the water returns.
    reads.append(ends + timedelta(seconds=60, microseconds=1))
    await _owner_says(ctx, 409, {"detail": "plan_expired"})
    assert await _refused(ctx, authorization) == (409, "plan_expired")
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]
    assert ctx["owner"].requests == {}


@pytest.mark.parametrize("change", ["moved", "second_well", "closed"])
async def test_a_retry_sees_a_well_changed_just_after_the_window(auto, monkeypatch, change):
    """An opening the slow owner still accepts would draw on the well of this moment."""
    ctx = auto
    await _budget(ctx, "1100")
    ends = datetime.now(UTC) + timedelta(minutes=10)
    authorization = ctx["owner"].authorize(ctx["f1"], mm=0.05, planned_end=ends.isoformat())
    await _owner_says(ctx, 503, "decision-service timeout")
    assert (await _refused(ctx, authorization))[0] == 503
    changed = ends + timedelta(seconds=20)
    if change == "moved":
        await _reassign(ctx, changed)
    elif change == "closed":
        await ctx["admin"].execute(
            "UPDATE field_irrigation_source_assignments SET valid_to = $3"
            " WHERE tenant_id = $1 AND field_id = $2",
            ctx["tenant"],
            ctx["f1"],
            changed,
        )
    else:
        await _assign(ctx, "f1", ctx["other_source"], since=datetime.now(UTC) - changed)
    reads = _platform_reads(monkeypatch, ends + timedelta(seconds=10))
    assert (await _refused(ctx, authorization))[0] == 503  # still on its own well: the owner's word
    reads.append(ends + timedelta(seconds=40))
    assert await _refused(ctx, authorization) == (409, "AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION")
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_an_exhausted_budget_refuses_and_the_owner_is_never_asked(auto):
    ctx = auto
    await _budget(ctx, "599")
    authorization = ctx["owner"].authorize(ctx["f1"])
    status, reason = await _refused(ctx, authorization)
    assert status == 409 and "VOLUME" in reason
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_two_fields_on_one_aquifer_at_once_share_what_is_left(auto):
    ctx = auto
    await _budget(ctx, "1000")  # room for one 600 m3 run, not two
    ctx["owner"].one_at_a_time = False
    pair = [ctx["owner"].authorize(ctx[f]) for f in ("f1", "f2")]
    results = await asyncio.gather(*(_execute(ctx, a) for a in pair), return_exceptions=True)
    refused = [r for r in results if isinstance(r, HTTPException)]
    assert len(refused) == 1 and refused[0].status_code == 409, results
    assert len(ctx["owner"].requests) == 1
    assert sorted([len(await _rows(ctx, a)) for a in pair]) == [0, 2]


async def test_manual_and_automatic_irrigation_draw_on_one_share(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    manual = _install(monkeypatch, ctx)
    await _transition(manual, ctx, await _execution(ctx, "f2"), "approved")
    _use_owner(ctx, monkeypatch)
    status, reason = await _refused(ctx, ctx["owner"].authorize(ctx["f1"]))
    assert status == 409 and "VOLUME" in reason


def _use_owner(ctx, monkeypatch):
    from api import decision_service_client

    monkeypatch.setattr(
        decision_service_client, "get_execution_plan_state", ctx["owner"].get_execution_plan_state
    )


# ── the owner's answer decides what happens to the reservation ───────────────────────────────
async def _owner_says(ctx, status, detail):
    async def refuse(_payload):
        raise HTTPException(status, detail=detail)

    ctx["owner"].before = refuse


@pytest.mark.parametrize(
    ("status", "detail"),
    [(409, {"detail": "target_mismatch"}), (404, {"detail": "x"}), (403, "no"), (422, [{}])],
)
async def test_a_definite_refusal_returns_the_water_and_a_later_execute_reserves_again(
    auto, status, detail
):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, status, detail)
    with pytest.raises(HTTPException) as err:
        await _execute(ctx, authorization)
    assert (err.value.status_code, err.value.detail) == (status, detail)
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]
    assert (await _balance(ctx))[1] == 0
    ctx["owner"].before = None
    assert (await _execute(ctx, authorization))["water_reservation"]["reused"] is False
    assert await _states(ctx, authorization) == ["cancelled"] * 2 + ["reserved"] * 2


@pytest.mark.parametrize("status", [502, 503, 504, 500, 429])
async def test_an_unknown_outcome_keeps_the_water_and_the_retry_reuses_it(auto, status):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, status, "unknown")
    code, _ = await _refused(ctx, authorization)
    assert code == (503 if status in (502, 503, 504) else status)
    before = [r["reservation_id"] for r in await _rows(ctx, authorization)]
    ctx["owner"].before = None
    out = await _execute(ctx, authorization)
    assert out["water_reservation"]["reused"] is True
    assert [r["reservation_id"] for r in await _rows(ctx, authorization)] == before
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_a_retry_of_held_water_still_reaches_the_owner_after_its_zone_was_renamed(auto):
    """The hold was made for the whole field. Refusing its retry here would keep the water held and
    leave the caller without the owner's answer."""
    ctx = auto
    await _budget(ctx, "1000")
    authorization = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, 503, "unknown")
    assert (await _refused(ctx, authorization))[0] == 503
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    before = await _rows(ctx, authorization)
    calls = len(ctx["owner"].asked)
    ctx["owner"].before = None
    ctx["owner"].plans[authorization]["target_zone_ids"] = ["UNKNOWN"]
    out = await _execute(ctx, authorization)
    assert out["water_reservation"]["reused"] is True
    assert len(ctx["owner"].asked) == calls + 1
    after = await _rows(ctx, authorization)
    assert [r["reservation_id"] for r in after] == [r["reservation_id"] for r in before]


async def test_a_lost_answer_is_replayed_and_never_reserves_twice(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    ctx["owner"].lose_answer = True
    assert (await _refused(ctx, authorization))[0] == 503
    ctx["owner"].lose_answer = False
    for _ in range(2):
        out = await _execute(ctx, authorization)
        assert out["replay"] is True and "water_reservation" not in out
    # Another key for the same authorization is refused; the request it names keeps its water.
    assert await _refused(ctx, authorization, key="k2") == (
        409,
        "execution_request_already_exists",
    )
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


@pytest.mark.parametrize("flag", ["true", "false"])
@pytest.mark.parametrize("progress", ["delivering", "accepted", "failed"])
async def test_a_replay_after_dispatch_reports_the_one_request_there_is(
    auto, monkeypatch, progress, flag
):
    """The first answer was lost and the actuator took the request before the caller came back."""
    ctx = auto
    monkeypatch.setenv(FLAG, flag)
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    ctx["owner"].lose_answer = True
    assert (await _refused(ctx, authorization))[0] == 503
    ctx["owner"].lose_answer, ctx["owner"].progress = False, progress
    for _ in range(2):
        out = await _execute(ctx, authorization)
        assert (out["state"], out["replay"]) == (progress, True)
        assert out["execution_request_id"] == ctx["owner"].requests[authorization]["id"]
    assert len(ctx["owner"].requests) == 1
    held = ["reserved", "reserved"] if flag == "true" else []
    assert await _states(ctx, authorization) == held


async def test_a_new_request_that_is_not_queued_is_no_proof(auto):
    ctx = auto
    await _budget(ctx, "2500")
    ctx["owner"].progress = "accepted"
    authorization = ctx["owner"].authorize(ctx["f1"])
    assert (await _refused(ctx, authorization))[0] == 503
    ctx["owner"].progress = "cancelled"  # a replay in a state decision-service does not have
    assert (await _refused(ctx, authorization))[0] == 503


async def test_two_concurrent_executes_hold_one_reservation(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    both = asyncio.Barrier(2)

    async def together(_payload):
        await asyncio.wait_for(both.wait(), 10)

    ctx["owner"].before, ctx["owner"].one_at_a_time = together, False
    results = await asyncio.gather(
        _execute(ctx, authorization, key="k1"),
        _execute(ctx, authorization, key="k2"),
        return_exceptions=True,
    )
    lost = [r for r in results if isinstance(r, HTTPException)]
    assert len(lost) == 1 and lost[0].status_code == 409, results
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_a_refused_attempt_never_drops_the_water_another_attempt_relies_on(auto):
    """A's answer is lost while B, on the same reservation, is refused for its own reason."""
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])

    async def answer(payload):
        if payload["idempotency_key"] == "A":
            raise HTTPException(504, detail="lost")
        raise HTTPException(409, detail={"detail": "target_mismatch"})

    ctx["owner"].before = answer
    assert (await _refused(ctx, authorization, key="A"))[0] == 503
    assert await _refused(ctx, authorization, key="B") == (409, "target_mismatch")
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_a_request_made_beside_this_attempt_keeps_the_water(auto):
    """A replica with the flag still off creates the request first: this one holds its water."""
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])

    async def other_replica(_payload):
        ctx["owner"].requests[authorization] = {"id": "exec-other", "key": "other"}

    ctx["owner"].before = other_replica
    assert await _refused(ctx, authorization) == (409, "execution_request_already_exists")
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_reuse_waits_for_a_release_of_the_same_authorization_to_finish(auto):
    """Otherwise an execute could reuse water that a refused one is returning, then open dry."""
    from api.irrigation_automatic_reservation import _cancel_group, _lock_authorization

    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, 503, "lost")
    await _refused(ctx, authorization)
    ctx["owner"].before = None
    tenant = str(ctx["tenant"])
    async with ctx["app"].transaction():
        await ctx["app"].execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
        await _lock_authorization(ctx["app"], tenant, authorization)
        waiting = asyncio.create_task(_execute(ctx, authorization))
        await asyncio.sleep(0.5)
        assert not waiting.done() and len(ctx["owner"].asked) == 1
        await _cancel_group(
            ctx["app"], tenant_id=tenant, dispatch_authorization_id=authorization, reason="refused"
        )
    assert (await waiting)["water_reservation"]["reused"] is False
    assert await _states(ctx, authorization) == ["cancelled"] * 2 + ["reserved"] * 2


async def test_a_crash_between_reserving_and_asking_is_recovered_by_the_same_authorization(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])

    async def die(_payload):
        raise asyncio.CancelledError

    ctx["owner"].before = die
    with pytest.raises(asyncio.CancelledError):
        await _execute(ctx, authorization)
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    assert ctx["owner"].requests == {}
    ctx["owner"].before = None
    assert (await _execute(ctx, authorization))["water_reservation"]["reused"] is True
    assert len(await _rows(ctx, authorization)) == 2


async def test_a_crashed_reservation_is_released_once_no_request_can_ever_exist(auto, monkeypatch):
    from api import irrigation_automatic_reservation as mod

    ctx = auto
    await _budget(ctx, "2500")
    soon = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    authorization = ctx["owner"].authorize(ctx["f1"], mm=0.05, planned_end=soon)

    async def die(_payload):
        raise asyncio.CancelledError

    ctx["owner"].before = die
    with pytest.raises(asyncio.CancelledError):
        await _execute(ctx, authorization)
    ctx["owner"].before = None
    await asyncio.sleep(2.2)
    # The window has closed, but not beyond the clock margin: not proven yet, so still held.
    assert await _refused(ctx, authorization) == (409, "plan_expired")
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    monkeypatch.setattr(mod, "_PLAN_CLOCK_SKEW", timedelta(0))
    assert await _refused(ctx, authorization) == (409, "plan_expired")
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]


# ── settlement from the as-applied record ────────────────────────────────────────────────────
async def test_measured_water_settles_the_reservation_once_and_returns_the_rest(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(450)
    out = await run.record()
    water = out["water_reservation"]
    assert (water["status"], Decimal(water["proven_m3"])) == ("settled", 450)
    assert Decimal(water["released_unused_m3"]) >= 150 and water["flags"] == []
    assert await _states(ctx, authorization) == ["released", "released"]
    assert await _balance(ctx) == (450, 0, 2050)
    for again in (await run.record(), *await asyncio.gather(run.record(), run.record())):
        assert again["water_reservation"]["status"] == "replayed"
    assert await _balance(ctx) == (450, 0, 2050)
    # The settled authorization can neither reserve nor drop anything again.
    assert (await _execute(ctx, authorization))["replay"] is True
    assert len(await _rows(ctx, authorization)) == 2


async def test_two_first_settlements_at_once_book_the_water_once(auto):
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    outs = await asyncio.gather(run.record(), run.record())
    assert sorted(o["water_reservation"]["status"] for o in outs) == ["replayed", "settled"]
    assert await _balance(ctx) == (450, 0, 2050)


async def test_an_overrun_is_booked_in_full_and_flagged_on_the_reservation(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(700)
    water = (await run.record())["water_reservation"]
    assert water["status"] == "settled" and Decimal(water["proven_m3"]) == 700
    assert water["flags"] == ["AUTOMATIC_USE_EXCEEDED_RESERVATION"]
    assert 99 < Decimal(water["overrun_m3"]) <= 100
    assert await _balance(ctx) == (700, 0, 1800)
    (event,) = await _flag_events(ctx, authorization)
    assert (event["measured_m3"], event["settlement"]) == ("700.0", "settled")


async def _flag_events(ctx, authorization):
    rows = await ctx["admin"].fetch(
        "SELECT e.payload FROM irrigation_resource_reservation_events e"
        " JOIN irrigation_resource_reservations r USING (tenant_id, reservation_id)"
        " WHERE r.execution_ref_id=$1 AND e.payload ? 'flags'",
        authorization,
    )
    return [json.loads(row["payload"]) for row in rows]


async def test_use_above_the_share_is_held_and_on_record_never_booked_as_less(auto):
    ctx = auto
    await _budget(ctx, "650")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(700)
    for _ in range(2):
        water = (await run.record())["water_reservation"]
        assert water["status"] == "pending_share_exceeded" and water["reservation_held"] is True
        assert "AQUIFER_SHARE_EXCEEDED" in water["flags"] and Decimal(water["measured_m3"]) == 700
    assert await _states(ctx, authorization) == ["active", "active"]
    used, _, left = await _balance(ctx)
    assert used == 0 and left == 0  # 700 of 650 are gone, not the 600 that were reserved
    assert len(await _flag_events(ctx, authorization)) == 1


async def test_a_provisional_run_books_nothing_until_a_late_measurement_settles_it(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    water = (await run.record())["water_reservation"]
    assert water["status"] == "provisional_unconfirmed" and water["reservation_held"] is True
    assert water["quality"] == "estimated_provisional"
    assert await _states(ctx, authorization) == ["active", "active"]
    assert (await _balance(ctx))[0] == 0 and (await _balance(ctx))[1] >= 600
    await run.metered(580)
    assert (await run.record())["water_reservation"]["status"] == "settled"
    assert await _balance(ctx) == (580, 0, 1920)


async def test_a_measurement_after_the_window_expired_still_settles(auto):
    from api.irrigation_reservation_lifecycle import expire_due, held_for_reconciliation

    ctx = auto
    await _budget(ctx, "2500")
    soon = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    authorization = await _dispatched(ctx, mm=0.05, planned_end=soon)  # 1 m3
    await asyncio.sleep(2.2)
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        assert (
            await expire_due(app, tenant_id=ctx["tenant"]) == 1
        )  # the valve's flow, not the water
        (held,) = await held_for_reconciliation(app, tenant_id=ctx["tenant"])
    assert sorted(await _states(ctx, authorization)) == ["expired", "reserved"]
    run = await Run(ctx, authorization).start()
    await run.metered(3)
    water = (await run.record())["water_reservation"]
    assert water["status"] == "settled" and water["aquifer_reservation_id"] == str(held)
    assert (await _balance(ctx))[:2] == (3, 0)


async def test_turning_the_flag_off_never_hides_water_already_reserved(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    monkeypatch.setenv(FLAG, "false")
    assert (await run.record())["water_reservation"]["status"] == "settled"


async def test_a_run_without_a_reservation_is_said_and_only_when_the_flag_is_on(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "2500")
    monkeypatch.setenv(FLAG, "false")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    assert "water_reservation" not in await run.record()
    monkeypatch.setenv(FLAG, "true")
    water = (await run.record())["water_reservation"]
    assert water["status"] == "use_unbooked_no_live_reservation"
    assert water["flags"] == ["AQUIFER_USE_WITHOUT_LIVE_RESERVATION"]
    dry = await Run(ctx, await _dispatched(ctx, "dry")).start()
    await dry.metered(10)
    assert "water_reservation" not in await dry.record()


async def test_a_settlement_fault_keeps_the_as_applied_evidence_and_the_water_held(
    auto, monkeypatch
):
    from api import irrigation_source_binding as binding

    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(450)
    real = binding.settle_aquifer_reservation

    async def fault(conn, **_):
        await conn.execute("SELECT 1/0")

    monkeypatch.setattr(binding, "settle_aquifer_reservation", fault)
    out = await run.record()
    assert out["volume_quality"] == "measured_meter"
    assert out["water_reservation"]["status"] == "settlement_refused"
    assert out["water_reservation"]["reason"] == "22012"
    truths = await ctx["admin"].fetchval(
        "SELECT count(*) FROM irrigation_water_ledger_reconciliations WHERE tenant_id=$1",
        ctx["tenant"],
    )
    assert truths == 1 and "reserved" in await _states(ctx, authorization)
    monkeypatch.setattr(binding, "settle_aquifer_reservation", real)
    assert (await run.record())["water_reservation"]["status"] == "settled"


async def test_the_excess_a_share_refused_still_reduces_what_others_may_reserve(auto):
    """600 m3 reserved, 800 drawn: a share of 900 leaves the next field 100, not 300."""
    ctx = auto
    await _budget(ctx, "750")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(800)
    assert (await run.record())["water_reservation"]["status"] == "pending_share_exceeded"
    share = "UPDATE irrigation_water_allocations SET daily_allocation_m3 = $2, budget_version = $3 WHERE tenant_id = $1"
    await ctx["admin"].execute(share, ctx["tenant"], 900, "v2")
    assert 99 < (await _balance(ctx))[2] <= 100
    over = ctx["owner"].authorize(ctx["f2"], mm=10)  # 200 m3
    status, reason = await _refused(ctx, over)
    assert status == 409 and "VOLUME" in reason
    assert (await _execute(ctx, ctx["owner"].authorize(ctx["f2"], mm=4)))["state"] == "queued"
    # Once the share takes it, it is booked, and the excess is counted once, not twice.
    assert (await run.record())["water_reservation"]["status"] == "settled"
    used, unsettled, left = await _balance(ctx)
    assert used == 800 and 80 <= unsettled < 81 and 19 < left <= 20


async def _assign(ctx, field, source, *, since=HOUR):
    """One more source for the field, beside what it already has."""
    await ctx["admin"].execute(
        "INSERT INTO field_irrigation_source_assignments"
        " (tenant_id, field_id, water_source_id, valid_from) VALUES ($1, $2, $3, $4)",
        ctx["tenant"],
        ctx[field],
        source,
        datetime.now(UTC) - since,
    )


async def _reassign(ctx, at, *, field="f1", budget=True):
    """The field moves to the well of another aquifer (and that aquifer has a budget)."""
    if budget:
        await _insert_budget(
            ctx["app"],
            ctx,
            share="1000",
            source=ctx["other_source"],
            kind="approved",
            aquifer=OTHER_AQUIFER,
            authority=AUTHORITY,
            valid_from=ctx["period"][0],
            valid_to=ctx["period"][1] + 24 * HOUR,
            period=ctx["period"],
        )
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET valid_to = $3"
        " WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx[field],
        at,
    )
    await ctx["admin"].execute(
        "INSERT INTO field_irrigation_source_assignments"
        " (tenant_id, field_id, water_source_id, valid_from) VALUES ($1, $2, $3, $4)",
        ctx["tenant"],
        ctx[field],
        ctx["other_source"],
        at,
    )


async def test_a_run_on_another_aquifers_well_is_never_booked_to_the_reserved_one(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await _reassign(ctx, run.opened - 2 * MINUTE)
    await run.metered(450)
    for _ in range(2):
        water = (await run.record())["water_reservation"]
        assert water["status"] == "held_source_changed" and water["reservation_held"] is True
        assert water["drawn_from_aquifers"] == [OTHER_AQUIFER]
        assert "AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION" in water["flags"]
    assert await _states(ctx, authorization) == ["active", "active"]
    used, unsettled, _ = await _balance(ctx)
    assert used == 0 and 600 <= unsettled < 601  # nothing booked here, and still held
    # The water left the other aquifer: 1000 - 450, whoever plans from it.
    used, _, left = await _balance(ctx, "other")
    assert (used, left) == (0, 550)
    (event,) = await _flag_events(ctx, authorization)
    assert (event["aquifer_id"], event["measured_m3"]) == (OTHER_AQUIFER, "450.0")


async def test_an_unmeasured_run_on_another_aquifer_counts_as_planned_until_measured(auto):
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await _reassign(ctx, run.opened - 2 * MINUTE)
    water = (await run.record())["water_reservation"]
    assert (water["status"], water["measured_m3"]) == ("held_source_changed", None)
    assert 399 < (await _balance(ctx, "other"))[2] <= 400  # 600 planned, of 1000
    await run.metered(450)
    await run.record()
    assert (await _balance(ctx, "other"))[2] == 550
    assert (await _balance(ctx))[0] == 0


async def test_a_run_across_a_change_of_well_is_held_not_split(auto):
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await _reassign(ctx, run.opened + 5 * MINUTE)
    await run.metered(450)
    assert (await run.record())["water_reservation"]["status"] == "held_source_changed"
    assert (await _balance(ctx))[0] == 0 and (await _balance(ctx, "other"))[2] == 550


async def test_a_run_whose_field_left_its_well_is_flagged_even_with_no_aquifer_to_name(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await _reassign(ctx, run.opened - 2 * MINUTE, budget=False)
    await run.metered(450)
    water = (await run.record())["water_reservation"]
    assert (water["status"], water["drawn_from_aquifers"]) == ("held_source_changed", [None])
    (event,) = await _flag_events(ctx, authorization)
    assert (event["aquifer_id"], event["measured_m3"]) == (None, "450.0")
    assert (await _balance(ctx))[0] == 0


async def test_a_change_of_well_after_the_run_changes_nothing(auto):
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await _reassign(ctx, run.closed + MINUTE)
    await run.metered(450)
    assert (await run.record())["water_reservation"]["status"] == "settled"
    assert await _balance(ctx) == (450, 0, 2050)


async def test_a_retry_after_the_field_changed_wells_asks_for_no_command(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, 503, "decision-service timeout")
    await _refused(ctx, authorization)
    ctx["owner"].before = None
    asked = len(ctx["owner"].asked)
    await _reassign(ctx, datetime.now(UTC))
    assert await _refused(ctx, authorization) == (409, "AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION")
    assert len(ctx["owner"].asked) == asked
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_a_run_that_ended_after_its_window_is_settled_and_flagged(auto):
    ctx = auto
    await _budget(ctx, "2500")
    now = datetime.now(UTC)
    ends = (now + timedelta(seconds=2)).isoformat()
    authorization = await _dispatched(ctx, mm=0.05, planned_end=ends)  # 1 m3
    await asyncio.sleep(2.2)
    run = Run(ctx, authorization)
    run.opened, run.closed = now - MINUTE, now + 4 * MINUTE
    await run.start()
    await run.metered(3)
    water = (await run.record(now=now + 10 * MINUTE))["water_reservation"]
    assert (water["status"], Decimal(water["proven_m3"])) == ("settled", 3)
    assert water["flags"] == [
        "AUTOMATIC_USE_EXCEEDED_RESERVATION",
        "AQUIFER_USE_OUTSIDE_RESERVED_WINDOW",
    ]
    assert await _balance(ctx) == (3, 0, 2497)


async def test_a_run_is_settled_although_the_budget_was_revoked_meanwhile(auto):
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    await _scope(ctx["approver"], ctx["tenant"])
    await ctx["approver"].execute(
        "UPDATE irrigation_water_allocations SET budget_revoked_at = now(),"
        " budget_revocation_reason = 'test' WHERE tenant_id = $1",
        ctx["tenant"],
    )
    assert (await run.record())["water_reservation"]["status"] == "settled"
    used = "SELECT daily_used_m3 FROM irrigation_water_allocations WHERE tenant_id = $1"
    assert await ctx["admin"].fetchval(used, ctx["tenant"]) == 450


async def test_water_drawn_on_a_cancelled_reservation_still_counts(auto):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    for row in await _rows(ctx, authorization):
        await ctx["admin"].execute(
            "SELECT transition_irrigation_reservation($1, $2, 'cancelled', 'test', NULL, $3)",
            ctx["tenant"],
            row["reservation_id"],
            uuid4(),
        )
    assert await _balance(ctx) == (0, 0, 1000)
    run = await Run(ctx, authorization).start()
    await run.metered(450)
    for _ in range(2):
        water = (await run.record())["water_reservation"]
        assert water["status"] == "use_unbooked_no_live_reservation"
    used, _, left = await _balance(ctx)
    assert (used, left) == (0, 550)
    assert len(await _flag_events(ctx, authorization)) == 1


async def _flow(run, *samples: tuple[int, float]):
    for minute, m3h in samples:
        await run.ctx["admin"].execute(
            "INSERT INTO device_telemetry (tenant_id, device_id, sensor_type, value, unit,"
            " recorded_at) VALUES ($1, $2, 'water_flow_rate', $3, 'm3/h', $4)",
            run.ctx["tenant"],
            run.meter,
            m3h,
            run.opened + minute * MINUTE,
        )


@pytest.mark.parametrize(
    ("evidence", "status", "flag"),
    [
        ("flow_gaps_read_zero", "zero_use_not_proven", "AQUIFER_ZERO_USE_NOT_PROVEN"),
        (
            "a_still_meter_beside_a_flow",
            "held_measurement_refused",
            "AQUIFER_MEASUREMENT_REFUSED",
        ),
    ],
)
async def test_an_opened_valve_is_not_proven_dry_by_gaps_or_a_still_meter(
    auto, evidence, status, flag
):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    if evidence == "flow_gaps_read_zero":
        await _flow(run, *((m, 0.0) for m in (1, 2, 3, 12, 13, 14)))
    else:
        await run.metered(0)
        await _flow(run, *((m, 30.0) for m in range(15)))
    for _ in range(2):
        out = await run.record()
        water = out["water_reservation"]
        assert out["reconciliation"]["truth"]["actual_volume_m3"] == 0, out["volume_quality"]
        assert water["status"] == status and water["reservation_held"] is True
        assert flag in water["flags"]
    assert await _states(ctx, authorization) == ["active", "active"]
    assert (await _balance(ctx))[1] >= 600


async def test_an_uncontradicted_totalizer_does_prove_that_nothing_flowed(auto):
    ctx = auto
    await _budget(ctx, "1000")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(0)
    assert (await run.record())["water_reservation"]["status"] == "settled"
    assert await _balance(ctx) == (0, 0, 1000)


@pytest.mark.parametrize("gap", ["no_close", "no_end_reading", "meter_reset"])
async def test_an_interrupted_run_is_held_never_zero(auto, gap):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start(close=gap != "no_close")
    if gap == "meter_reset":
        await run.metered(-400)
    elif gap == "no_end_reading":
        await run.metered(100, end=False)
    else:
        await run.metered(100)
    water = (await run.record())["water_reservation"]
    assert water["status"] == "provisional_unconfirmed" and water["reservation_held"] is True
    assert await _states(ctx, authorization) == ["active", "active"]
    assert (await _balance(ctx))[1] >= 600


async def test_a_weaker_estimate_after_the_meter_settled_is_named_not_counted(auto):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(80)
    await _flow(run, *((m, 1000.0) for m in range(15)))  # 250 m3; the meter wins
    assert (await run.record())["water_reservation"]["status"] == "settled"
    await ctx["admin"].execute(  # a reading that resets the totalizer inside the bracket
        "INSERT INTO device_telemetry (tenant_id, device_id, sensor_type, value, unit, recorded_at)"
        " VALUES ($1, $2, 'water_meter_total', 5, 'm3', $3)",
        ctx["tenant"],
        run.meter,
        run.opened + 7 * MINUTE,
    )
    correction = (await run.record())["water_reservation"]["correction"]
    assert correction["later_quality"] == "derived_flow_time"
    assert Decimal(correction["later_m3"]) > 200
    assert await _balance(ctx) == (80, 0, 920)


# ── proven never to have run ─────────────────────────────────────────────────────────────────
NOT_SENT = "publish_failed:not_handed_to_broker"


@pytest.mark.parametrize("state", ["simulated", "device_rejected", NOT_SENT])
async def test_a_command_proven_never_to_have_run_returns_its_water(auto, state):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start(state, close=False)
    assert (await run.record())["water_reservation"]["status"] == "released_never_ran"
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]
    assert (await _balance(ctx))[1] == 0


@pytest.mark.parametrize(
    "state",
    [
        "queued",
        "queued:publish_outcome_unknown",
        "published",
        "publish_failed",  # an older actuator: the message may have reached the broker
        "publish_failed:something_else",
        "expired",
        "expired:publication_unconfirmed",
        "expired:no_device_ack_before_deadline",
    ],
)
async def test_a_command_not_proven_unrun_keeps_its_water(auto, state):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start(state, close=False)
    water = (await run.record())["water_reservation"]
    assert water["status"] == "held_start_not_confirmed" and water["reservation_held"] is True
    assert (await _refused(ctx, ctx["owner"].authorize(ctx["f2"])))[0] == 409
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_proven_unused_water_is_freed_for_the_next_field_without_an_operator(auto):
    ctx = auto
    await _budget(ctx, "1000")
    unused = await _dispatched(ctx)
    await Run(ctx, unused).start("device_rejected", close=False)
    assert (await _execute(ctx, ctx["owner"].authorize(ctx["f2"])))["state"] == "queued"
    assert await _states(ctx, unused) == ["cancelled", "cancelled"]


async def test_an_end_of_opening_close_is_neither_a_run_nor_a_doubt_about_one(auto):
    """The CLOSE queued with every OPEN (ADR-0048), and the one asked for again, open nothing."""
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start(NOT_SENT, close=False)
    for state, status, command_id in (
        ("queued", "queued", "cmd-end"),
        (None, "close_asked_again", None),
    ):
        await ctx["admin"].execute(
            "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
            " triggered_by, command_id, delivery_state, queued_at, ack_deadline) VALUES ($1, $2,"
            " 'close', $3::jsonb, $4, 'open_end', $5, $6, now(), now() + interval '1 hour')",
            ctx["tenant"],
            run.actuator,
            json.dumps(
                {
                    "ends_command_id": run.open_id,
                    "execution_plan_id": ctx["owner"].plans[authorization]["execution_plan_id"],
                }
            ),
            status,
            command_id and f"{command_id}-{uuid4().hex}",
            state,
        )
    assert (await run.record())["water_reservation"]["status"] == "released_never_ran"
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]


async def test_a_second_open_of_the_plan_is_no_proof_that_nothing_ran(auto):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start("device_rejected", close=False)
    await run.command("open", run.opened, "published")
    assert (await run.record())["water_reservation"]["status"] == "held_start_not_confirmed"


# ── runs opened before the flag was on: no reservation exists, the water was drawn ────────────
async def _unreserved(ctx, monkeypatch, m3=None, field="f1"):
    monkeypatch.setenv(FLAG, "false")
    run = await Run(ctx, await _dispatched(ctx, field)).start()
    if m3 is not None:
        await run.metered(m3)
    monkeypatch.setenv(FLAG, "true")
    return run


async def test_use_without_any_reservation_leaves_less_for_the_next_field(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    run = await _unreserved(ctx, monkeypatch, 800)
    for _ in range(3):  # counted once, however often it is recorded
        water = (await run.record())["water_reservation"]
        assert water["status"] == "use_unbooked_no_live_reservation"
        assert water["counted_on_aquifers"] == {AQUIFER: "800"}
        assert await _balance(ctx) == (0, 0, 200)
    status, reason = await _refused(ctx, ctx["owner"].authorize(ctx["f2"], mm=45))  # 900 m3
    assert status == 409 and "VOLUME" in reason
    assert (await _execute(ctx, ctx["owner"].authorize(ctx["f2"], mm=9)))["state"] == "queued"
    monkeypatch.setenv(FLAG, "false")  # off: planning reads what it read before
    assert (await _balance(ctx))[2] > 800


async def _well_graph(ctx, field="f1", *, days_ago=1, source="source"):
    """The season's capability graph names a well, and no assignment row does."""
    async with ctx["admin"].transaction():
        await ctx["admin"].execute("SET LOCAL session_replication_role = replica")
        await ctx["admin"].execute(
            "INSERT INTO canonical_irrigation_capability_graphs (capability_id, tenant_id,"
            " project_id, field_id, season_id, well_id, pump_id, machine_id, controller_id,"
            " energy_system_id, status, maximum_flow_lps, maximum_daily_depth_mm,"
            " maximum_safe_depth_mm_event, terminal_pressure_bar, capability_digest, payload,"
            " created_at) SELECT 'cert-graph-' || gen_random_uuid(), $1, $2, $3, 'season-1',"
            " COALESCE((SELECT w.id FROM irrigation_wells w WHERE w.tenant_id = $1"
            " AND w.water_source_id = $4 LIMIT 1), gen_random_uuid()), gen_random_uuid(), gen_random_uuid(),"
            " gen_random_uuid(), gen_random_uuid(), 'verified', 1, 1, 1, 1, repeat('a', 64), '{}',"
            " now() - make_interval(days => $5)",
            ctx["tenant"],
            ctx["project"],
            ctx[field],
            ctx[source],
            days_ago,
        )


async def test_a_well_known_only_from_the_seasons_graph_counts_too(auto, monkeypatch):
    """The gate calls it a well field by that graph, so its use may not count nowhere."""
    ctx = auto
    await _budget(ctx, "1000")
    await ctx["admin"].execute(
        "DELETE FROM field_irrigation_source_assignments WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
    )
    await _well_graph(ctx)
    run = await _unreserved(ctx, monkeypatch, 800)
    for _ in range(2):
        water = (await run.record())["water_reservation"]
        assert water["counted_on_aquifers"] == {AQUIFER: "800"}
        assert (await _balance(ctx))[2] == 200
    assert (await _refused(ctx, ctx["owner"].authorize(ctx["f2"], mm=45)))[0] == 409  # 900 m3
    # An assignment says more than the graph, and only the newest graph speaks.
    await _assign(ctx, "f1", ctx["other_source"], since=2 * HOUR)
    assert (await _balance(ctx))[2] == 1000
    await ctx["admin"].execute(
        "DELETE FROM field_irrigation_source_assignments WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
    )
    assert (await _balance(ctx))[2] == 200
    await _well_graph(ctx, days_ago=0, source="other_source")
    assert (await _balance(ctx))[2] == 200, "a graph made after the run moved its water away"
    status, _ = await _refused(ctx, ctx["owner"].authorize(ctx["f2"], mm=45))  # 900 m3
    assert status == 409


async def test_of_the_graphs_made_before_a_run_ended_the_newest_speaks(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    await ctx["admin"].execute(
        "DELETE FROM field_irrigation_source_assignments WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
    )
    await _well_graph(ctx, days_ago=0)  # made after the run: until there is another, it speaks
    run = await _unreserved(ctx, monkeypatch, 800)
    await run.record()
    assert (await _balance(ctx))[2] == 200
    await _well_graph(ctx, days_ago=5)
    await _well_graph(ctx, days_ago=2, source="other_source")
    assert (await _balance(ctx))[2] == 1000
    await _well_graph(ctx, days_ago=1)
    assert (await _balance(ctx))[2] == 200


async def test_an_assignment_renewed_during_the_run_counts_it_once(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    run = await _unreserved(ctx, monkeypatch, 800)
    await ctx["admin"].execute(  # opened 20, closed 5 minutes ago: the same well, two rows
        "UPDATE field_irrigation_source_assignments SET valid_to = $3"
        " WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
        run.opened + 5 * MINUTE,
    )
    await _assign(ctx, "f1", ctx["source"], since=datetime.now(UTC) - run.opened - 5 * MINUTE)
    assert (await run.record())["water_reservation"]["counted_on_aquifers"] == {AQUIFER: "800"}
    assert (await _balance(ctx))[2] == 200


async def test_an_unreserved_run_with_an_unproven_zero_counts_as_planned(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    run = await _unreserved(ctx, monkeypatch)
    await _flow(run, *((minute, 0.0) for minute in range(16)))
    assert (await run.record())["volume_quality"] == "derived_flow_time"
    assert (await _balance(ctx))[2] == 400  # 600 planned


async def test_an_unreserved_run_does_not_count_in_a_period_it_did_not_open_in(auto, monkeypatch):
    """The well's first budget began after the valve had opened: that period owes nothing."""
    ctx = auto
    run = await _unreserved(ctx, monkeypatch, 800)
    period = (run.opened + 5 * MINUTE, run.opened + 24 * HOUR)
    await _insert_budget(
        ctx["app"],
        ctx,
        share="1000",
        kind="approved",
        aquifer=AQUIFER,
        authority=AUTHORITY,
        valid_from=period[0],
        valid_to=period[1],
        period=period,
    )
    assert (await run.record())["water_reservation"]["counted_on_aquifers"] == {}
    assert (await _balance(ctx))[2] == 1000


# ── one dose per field and deficit (ADR-0060 can seal two runs for it) ───────────────────────
HELD = (409, "AQUIFER_FIELD_WATER_ALREADY_HELD")
STALE = (409, "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED")
UNBOOKED = (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")


async def _later(ctx) -> str:
    """A decision made well after what is on record now: the record is five minutes old by then."""
    async with ctx["admin"].transaction():
        await ctx["admin"].execute("SET LOCAL session_replication_role = replica")
        for table, column in (
            ("as_applied_irrigation_runs", "created_at"),
            ("irrigation_water_ledger_reconciliations", "created_at"),
            ("irrigation_water_ledger_reconciliations", "reconciled_at"),
        ):
            await ctx["admin"].execute(
                f"UPDATE {table} SET {column} = {column} - interval '5 minutes'"
                f" WHERE tenant_id = $1",
                ctx["tenant"],
            )
    return datetime.now(UTC).isoformat()


async def _state_balance(ctx, field, *, day=0, minutes_ago=2.0, mm=12.0):
    """A person enters the field's depletion for a day."""
    await ctx["admin"].execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, decision,"
        " created_by, created_at) VALUES ($1, $2, $3, $4, 'irrigate', 'person',"
        " now() - make_interval(secs => $5))",
        ctx["tenant"],
        ctx[field],
        _ledger_day(day),
        mm,
        minutes_ago * 60,
    )


def _ledger_day(back=0):
    from api.water_ledger_compute import ledger_today

    return ledger_today() - timedelta(days=back)


async def test_two_runs_for_one_deficit_give_one_dose(auto):
    ctx = auto
    await _budget(ctx, "2500")
    first, second = (ctx["owner"].authorize(ctx["f1"]) for _ in range(2))
    held = await _execute(ctx, first)
    assert await _refused(ctx, second) == HELD
    assert ctx["said"]["execution_plan_id"] == held["execution_plan_id"]
    since = datetime.fromisoformat(ctx["said"]["since"])
    assert timedelta(0) <= datetime.now(UTC) - since < MINUTE
    assert held["execution_plan_id"] in ctx["said"]["message_ar"]
    assert (
        await _refused(ctx, ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx))) == HELD
    )
    run = await Run(ctx, first).start()
    await run.metered(550)
    assert (await run.record())["water_reservation"]["status"] == "settled"
    assert await _refused(ctx, second) == STALE  # it still answers the deficit already watered
    assert await _rows(ctx, second) == [] and len(ctx["owner"].requests) == 1
    assert (await _balance(ctx))[:2] == (550, 0)
    # Another field, and a decision that could read this run, are not held back.
    assert (await _execute(ctx, ctx["owner"].authorize(ctx["f2"])))["state"] == "queued"
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx))
    assert (await _execute(ctx, fresh))["state"] == "queued"


async def test_two_runs_for_one_deficit_at_once_give_one_dose(auto):
    ctx = auto
    await _budget(ctx, "2500")
    ctx["owner"].one_at_a_time = False
    for _ in range(3):
        pair = [ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx)) for _ in range(2)]
        results = await asyncio.gather(*(_execute(ctx, a) for a in pair), return_exceptions=True)
        refused = [r for r in results if isinstance(r, HTTPException)]
        assert [(r.status_code, r.detail["code"]) for r in refused] == [HELD], results
        winner = pair[1 - results.index(refused[0])]
        run = await Run(ctx, winner).start(NOT_SENT, close=False)  # returns the water
        await run.record()
        assert await _states(ctx, winner) == ["cancelled", "cancelled"]


async def test_a_run_proven_not_to_have_watered_is_no_dose(auto):
    ctx = auto
    await _budget(ctx, "2500")
    first, second, third = (ctx["owner"].authorize(ctx["f1"]) for _ in range(3))
    await _execute(ctx, first)
    await Run(ctx, first).start("simulated", close=False)
    await _execute(ctx, second)  # the first command never opened anything
    run = await Run(ctx, second).start()
    await run.metered(0)
    await run.record()
    assert (await _execute(ctx, third))["state"] == "queued"  # a totalizer proved zero


async def test_a_run_nobody_measured_stops_every_later_dose_until_a_person_states_the_balance(
    auto,
):
    """Nothing in a decision says that it saw the unmeasured run, so its date proves nothing."""
    ctx = auto
    await _budget(ctx, "2500")
    first, second = (ctx["owner"].authorize(ctx["f1"]) for _ in range(2))
    await _execute(ctx, first)
    run = await Run(ctx, first).start()
    assert (await run.record())["water_reservation"]["status"] == "provisional_unconfirmed"
    window = {
        "planned_start": (datetime.now(UTC) + 6 * HOUR).isoformat(),  # the first one's is taken
        "planned_end": (datetime.now(UTC) + 9 * HOUR).isoformat(),
    }

    def later(at):
        return ctx["owner"].authorize(ctx["f1"], decided_at=at, **window)

    assert await _refused(ctx, second) == UNBOOKED
    said = ctx["said"]  # which run, since when, and what frees the field
    assert said["execution_plan_id"] == run.plan.execution_plan_id and said["field_id"] == ctx["f1"]
    assert datetime.fromisoformat(said["since"]) == run.closed and said["stated_before"] is None
    assert run.plan.execution_plan_id in said["message_ar"] and "depletion_mm" in said["message_ar"]
    assert await _refused(ctx, later(await _later(ctx))) == UNBOOKED
    # A date that no entry may have says nothing, not even that a decision came before it.
    before_it = (datetime.now(UTC) - 4 * MINUTE).isoformat()
    await _state_balance(ctx, "f1", day=-2)
    assert await _refused(ctx, later(before_it)) == UNBOOKED
    await _state_balance(ctx, "f1", day=1)  # the balance of a day before the run holds none of it
    assert await _refused(ctx, later(await _later(ctx))) == UNBOOKED
    await _state_balance(ctx, "f1")  # closed 5 minutes ago, stated 2 minutes ago
    before_it = (datetime.now(UTC) - 4 * MINUTE).isoformat()
    assert await _refused(ctx, later(before_it)) == STALE
    assert (
        ctx["said"]["execution_plan_id"] == run.plan.execution_plan_id
        and "قرار" in ctx["said"]["message_ar"]
    )
    assert (await _execute(ctx, later(await _later(ctx))))["state"] == "queued"
    assert await _states(ctx, first) == ["active", "active"]  # its water is still held


async def test_a_balance_stated_before_the_run_ended_does_not_know_it(auto):
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    await (await Run(ctx, first).start()).record()
    await _state_balance(ctx, "f1", day=1, minutes_ago=6)  # it closed 5 minutes ago
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx))
    assert await _refused(ctx, fresh) == UNBOOKED
    assert ctx["said"]["stated_before"] is None  # a figure of an earlier day is not in the way
    await _state_balance(ctx, "f1", minutes_ago=6)
    assert await _refused(ctx, fresh) == UNBOOKED
    assert ctx["said"]["stated_before"]["ledger_date"] == _ledger_day().isoformat()
    # A later statement for a later day is what counts, and is never called an earlier one.
    await _state_balance(ctx, "f1", day=-1)
    from api.irrigation_automatic_reservation import _STATED_BEFORE_SQL

    ended = datetime.fromisoformat(ctx["said"]["since"])
    said = await ctx["admin"].fetchrow(_STATED_BEFORE_SQL, ctx["f1"], ended, "UTC", "worker", [])
    assert said["ledger_date"] == _ledger_day()


async def _enter(ctx, field, mm, *, day=0, only=None, **note):
    """The one route through which a person states a depletion."""
    from api.routers import water_ledger as route

    body = {"depletion_mm": mm, **note} if only is None else dict.fromkeys(only)
    entry = route.WaterLedgerUpsertRequest(ledger_date=_ledger_day(day).isoformat(), **body)
    answer = await route.upsert_water_ledger(entry, field_id=ctx[field], user=_user(ctx))
    assert answer["persisted"] is True


@pytest.mark.parametrize("exit_by", ["a_new_note", "the_next_day", "another_figure"])
async def test_the_same_figure_entered_again_is_refused_by_name_and_the_named_exit_works(
    auto, exit_by
):
    """The ledger cannot tell a person who repeats 0.0 from an outbox that sends it again."""
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    note, cleared = {"decision": "morning round"}, {"decision": None}
    await _enter(ctx, "f1", 0.0, **note)
    await _enter(ctx, "f1", 0.0, **cleared)  # must not make the first entry look new later
    await ctx["admin"].execute(
        "UPDATE water_ledger SET created_at = now() - interval '6 minutes' WHERE field_id = $1",
        ctx["f1"],
    )
    await (await Run(ctx, first).start()).record()  # closed 5 minutes ago
    for again in (note, {}, note, cleared, note, {"decision": " "}, note):
        await _enter(ctx, "f1", 0.0, **again)  # nobody said anything new
    await _enter(ctx, "f1", None, only=("decision",))  # nor does an entry without the figure
    await _enter(ctx, "f1", 0.0, **note)
    window = {
        "planned_start": (datetime.now(UTC) + 6 * HOUR).isoformat(),
        "planned_end": (datetime.now(UTC) + 9 * HOUR).isoformat(),
    }

    async def fresh():
        # An entry just made is 2 minutes old by the time of the decision.
        await ctx["admin"].execute(
            "UPDATE water_ledger SET created_at = created_at - interval '2 minutes'"
            " WHERE field_id = $1 AND created_at > now() - interval '1 minute'",
            ctx["f1"],
        )
        decided = await _later(ctx)
        return ctx["owner"].authorize(ctx["f1"], decided_at=decided, **window)

    assert await _refused(ctx, await fresh()) == UNBOOKED
    stated = ctx["said"]["stated_before"]
    assert (stated["ledger_date"], stated["depletion_mm"]) == (_ledger_day().isoformat(), 0.0)
    assert "اليوم التالي" in ctx["said"]["message_ar"] and "decision" in ctx["said"]["message_ar"]
    if exit_by == "a_new_note":
        await _enter(ctx, "f1", 0.0, decision="checked after the run")
    elif exit_by == "the_next_day":
        await _enter(ctx, "f1", 0.0, day=-1)
    else:  # and back: the ledger then says when the second one was stated
        await _enter(ctx, "f1", 0.1)
        await _enter(ctx, "f1", 0.0)
    assert (await _execute(ctx, await fresh()))["state"] == "queued"


async def test_a_decision_made_right_after_the_entry_is_told_to_wait_a_minute(auto):
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    await (await Run(ctx, first).start()).record()
    window = {
        "planned_start": (datetime.now(UTC) + 6 * HOUR).isoformat(),
        "planned_end": (datetime.now(UTC) + 9 * HOUR).isoformat(),
    }
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx), **window)
    assert await _refused(ctx, fresh) == UNBOOKED
    assert "دقيقة" in ctx["said"]["message_ar"]
    await _enter(ctx, "f1", 12.0)
    decided = datetime.now(UTC)
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=decided.isoformat(), **window)
    assert await _refused(ctx, fresh) == STALE
    assert "دقيقة" in ctx["said"]["message_ar"]
    entered = datetime.fromisoformat(ctx["said"]["since"])
    assert timedelta(0) <= decided - entered < MINUTE
    # The wait it asks for is enough.
    await ctx["admin"].execute(
        "UPDATE water_ledger SET created_at = created_at - interval '1 minute' WHERE field_id = $1",
        ctx["f1"],
    )
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=decided.isoformat(), **window)
    assert (await _execute(ctx, fresh))["state"] == "queued"


async def test_a_note_goes_with_the_figure_it_was_written_for(auto):
    ctx = auto

    async def stored():
        return await ctx["admin"].fetchrow(
            "SELECT depletion_mm, decision FROM water_ledger WHERE field_id = $1", ctx["f1"]
        )

    await _enter(ctx, "f1", 20.0, decision="A")
    await _enter(ctx, "f1", 20.0, decision=None)
    assert tuple(await stored()) == (20.0, "A")
    await _enter(ctx, "f1", 20.0, decision="B")
    assert tuple(await stored()) == (20.0, "B")
    await _enter(ctx, "f1", 21.0, decision=None)
    assert tuple(await stored()) == (21.0, None)
    await _enter(ctx, "f1", 21.0, decision="C")
    await _enter(ctx, "f1", None, decision=None)  # the balance itself is withdrawn
    assert tuple(await stored()) == (None, None)
    await _enter(ctx, "f1", None, decision="D")
    await _enter(ctx, "f1", None, decision=None)  # no figure that a replay could renew
    assert tuple(await stored()) == (None, None)
    await ctx["admin"].execute(  # a worker's day: its flags are not a person's note
        "UPDATE water_ledger SET depletion_mm = 20, decision = 'auto:daily_balance',"
        " created_by = 'water-balance-auto' WHERE field_id = $1",
        ctx["f1"],
    )
    await _enter(ctx, "f1", 20.0, decision=None)
    assert tuple(await stored()) == (20.0, None)


async def test_a_run_whose_valve_never_confirmed_its_close_says_so(auto):
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    await (await Run(ctx, first).start(close=False)).record()
    assert await _refused(ctx, ctx["owner"].authorize(ctx["f1"])) == UNBOOKED
    assert "أغلِقه" in ctx["said"]["message_ar"]


async def test_the_workers_own_balance_is_nobodys_statement(auto):
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    await (await Run(ctx, first).start()).record()
    await _state_balance(ctx, "f1")
    await ctx["admin"].execute(
        "UPDATE water_ledger SET created_by = 'water-balance-auto', decision = 'auto:daily_balance'"
        " WHERE field_id = $1",
        ctx["f1"],
    )
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx))
    assert await _refused(ctx, fresh) == UNBOOKED


async def test_a_balance_the_worker_rests_on_itself_books_no_unmeasured_run(auto):
    """Heavy rain brings the worker's balance to zero, which rests on no earlier day: still nobody
    booked a volume, and what a person said before the run ended does not know it."""
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    await (await Run(ctx, first).start()).record()
    await _state_balance(ctx, "f1", minutes_ago=6)  # it closed 5 minutes ago
    await _state_balance(ctx, "f1", day=-1, mm=0.0)
    await ctx["admin"].execute(
        "UPDATE water_ledger SET created_by = 'water-balance-auto',"
        " decision = 'auto:daily_balance' WHERE field_id = $1 AND ledger_date = $2",
        ctx["f1"],
        _ledger_day(-1),
    )
    from api.water_ledger_auto import provisional_automatic_runs

    said = await provisional_automatic_runs(ctx["admin"], ctx["f1"])
    assert said["blocking"] == []  # the ledger's own rule would let the next dose through
    fresh = ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx))
    assert await _refused(ctx, fresh) == UNBOOKED


async def test_a_decision_dated_in_the_future_is_refused(auto):
    ctx = auto
    await _budget(ctx, "2500")
    now = datetime.now(UTC)
    ahead = ctx["owner"].authorize(ctx["f1"], decided_at=(now + 90 * SECOND).isoformat())
    assert await _refused(ctx, ahead) == (409, "AQUIFER_DECISION_DATED_IN_THE_FUTURE")
    assert await _rows(ctx, ahead) == [] and ctx["owner"].requests == {}
    close = ctx["owner"].authorize(ctx["f1"], decided_at=(now + 30 * SECOND).isoformat())
    assert (await _execute(ctx, close))["state"] == "queued"  # two clocks


async def test_a_run_made_without_a_reservation_is_a_dose_too(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "2500")
    second = ctx["owner"].authorize(ctx["f1"])
    await (await _unreserved(ctx, monkeypatch, 500)).record()
    assert await _refused(ctx, second) == STALE
    assert (await _execute(ctx, ctx["owner"].authorize(ctx["f1"], decided_at=await _later(ctx))))[
        "state"
    ]


async def test_a_plan_that_does_not_say_when_it_was_decided_is_refused(auto):
    ctx = auto
    await _budget(ctx, "2500")
    for value in (None, "yesterday"):
        authorization = ctx["owner"].authorize(ctx["f1"], decided_at=value)
        assert await _refused(ctx, authorization) == (503, "AQUIFER_PLAN_STATE_INCOMPLETE")
        assert await _rows(ctx, authorization) == []


async def test_an_unreserved_run_counts_as_planned_until_it_is_measured(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    run = await _unreserved(ctx, monkeypatch)
    await run.record()
    assert (await _balance(ctx))[2] == 400  # 600 planned
    await run.metered(450)
    await run.record()
    assert (await _balance(ctx))[2] == 550


async def test_a_reservation_waits_for_an_unreserved_use_being_recorded(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "1000")
    run = await _unreserved(ctx, monkeypatch, 800)
    await _other_field_waits_and_is_refused(ctx, run)


async def test_a_reservation_waits_for_a_use_being_recorded_on_its_aquifer(auto):
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    for row in await _rows(ctx, authorization):
        await ctx["admin"].execute(
            "SELECT transition_irrigation_reservation($1, $2, 'cancelled', 'test', NULL, $3)",
            ctx["tenant"],
            row["reservation_id"],
            uuid4(),
        )
    run = await Run(ctx, authorization).start()
    await run.metered(800)
    await _other_field_waits_and_is_refused(ctx, run)


async def _other_field_waits_and_is_refused(ctx, run):
    """800 m3 of 1000 is recorded but not committed when another field asks for 600."""
    from api.irrigation_closed_loop_runtime import record_automatic_irrigation_as_applied
    from api.platform_runtime import tenant_connection

    ctx["owner"].one_at_a_time = False
    async with tenant_connection(_user(ctx)) as conn:
        await record_automatic_irrigation_as_applied(
            conn,
            plan=run.plan,
            actuator_device_id=run.actuator,
            open_command_id=run.open_id,
            close_command_id=run.close_id,
        )
        asks = asyncio.create_task(_refused(ctx, ctx["owner"].authorize(ctx["f2"])))
        await _until_waiting(asks)
    status, reason = await asyncio.wait_for(asks, 20)
    assert status == 409 and "VOLUME" in reason
    assert await _balance(ctx) == (0, 0, 200)


async def test_two_wells_never_hold_two_shares_of_one_aquifer_at_one_time(auto, monkeypatch):
    """v293 keeps one budget row per aquifer and instant, so no use can count in two of them."""
    ctx = auto
    await _budget(ctx, "1000")
    with pytest.raises(asyncpg.ExclusionViolationError):
        await _insert_budget(
            ctx["app"],
            ctx,
            share="900",
            source=ctx["other_source"],
            kind="approved",
            aquifer=AQUIFER,
            authority=AUTHORITY,
            valid_from=ctx["period"][0],
            valid_to=ctx["period"][1] + 24 * HOUR,
            period=ctx["period"],
        )
    # A field on two wells, one of them with the aquifer's row: the run counts there, once.
    run = await _unreserved(ctx, monkeypatch, 800)
    await _assign(ctx, "f1", ctx["other_source"], since=2 * HOUR)
    for _ in range(2):
        water = (await run.record())["water_reservation"]
        assert water["counted_on_aquifers"] == {AQUIFER: "800"}
        assert (await _balance(ctx))[2] == 200


@pytest.mark.parametrize("reserved", [True, False], ids=["reserved", "unreserved"])
async def test_a_run_across_a_period_end_counts_in_the_period_it_opened_in(
    auto, monkeypatch, reserved
):
    """The aquifer's row passes from one well to its other one at the end of the period."""
    from api.irrigation_automatic_reservation import unbooked_automatic_use_m3

    ctx = auto
    now = datetime.now(UTC)
    ends = now + timedelta(seconds=2) if reserved else now - 10 * MINUTE
    periods = ((now - 2 * HOUR, ends), (ends, now + 22 * HOUR))
    for version, period, well in zip(
        ("v1", "v2"), periods, (ctx["source"], ctx["other_source"]), strict=True
    ):
        await _insert_budget(
            ctx["app"],
            ctx,
            share="1000",
            source=well,
            kind="approved",
            aquifer=AQUIFER,
            authority=AUTHORITY,
            version=version,
            valid_from=period[0],
            valid_to=period[1],
            season=version,
            period=period,
        )
    if reserved:
        run = Run(ctx, await _dispatched(ctx, mm=0.05, planned_end=ends.isoformat()))  # 1 m3
        await asyncio.sleep(2.2)
        run.opened, run.closed = now - MINUTE, now + 4 * MINUTE
        await run.start()
        await run.metered(3)
        assert (await run.record(now=now + 10 * MINUTE))["water_reservation"]["status"] == "settled"
    else:
        run = await _unreserved(ctx, monkeypatch, 800)  # opened 20, closed 5 minutes ago
        await run.record()
    used = await ctx["admin"].fetch(
        "SELECT daily_used_m3 FROM irrigation_water_allocations WHERE tenant_id = $1"
        " ORDER BY budget_version",
        ctx["tenant"],
    )
    assert [row["daily_used_m3"] for row in used] == ([3, 0] if reserved else [0, 0])
    async with ctx["app"].transaction():
        await _scope(ctx["app"], ctx["tenant"])
        unbooked = [
            await unbooked_automatic_use_m3(
                ctx["app"],
                tenant_id=str(ctx["tenant"]),
                shared_resource_id=AQUIFER,
                period_start=period[0],
                period_end=period[1],
            )
            for period in periods
        ]
    assert unbooked == ([0, 0] if reserved else [800, 0])


# ── the refused execute beside other attempts ───────────────────────────────────────────────
async def test_a_refusal_waits_for_an_attempt_of_the_same_authorization_being_recorded(auto):
    """Otherwise it releases the water that the attempt it cannot see yet relies on."""
    from api.irrigation_automatic_reservation import (
        HeldReservation,
        _lock_authorization,
        _record_event,
    )

    ctx = auto
    await _budget(ctx, "2500")
    authorization, tenant = ctx["owner"].authorize(ctx["f1"]), str(ctx["tenant"])
    asked, answer = asyncio.Event(), asyncio.Event()

    async def refuse(_payload):
        asked.set()
        await answer.wait()
        raise HTTPException(409, detail={"detail": "target_mismatch"})

    ctx["owner"].before = refuse
    refused = asyncio.create_task(_refused(ctx, authorization))
    await asyncio.wait_for(asked.wait(), 20)
    (row, *_) = [r for r in await _rows(ctx, authorization) if r["resource_node_id"] == ctx["n1"]]
    other = HeldReservation(tenant, authorization, "plan", uuid4(), row["created_at"], {})
    async with ctx["app"].transaction():
        await _scope(ctx["app"], ctx["tenant"])
        await _lock_authorization(ctx["app"], tenant, authorization)
        answer.set()
        await _until_waiting(refused)
        await _record_event(
            ctx["app"],
            other,
            row["reservation_id"],
            causation_id=other.attempt_id,
            payload={"attempt_state": "requested"},
        )
    assert await asyncio.wait_for(refused, 20) == (409, "target_mismatch")
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_a_late_refusal_keeps_the_water_when_the_owner_holds_a_request(auto, monkeypatch):
    from api import irrigation_automatic_reservation as mod

    ctx = auto
    await _budget(ctx, "2500")
    monkeypatch.setattr(mod, "_PLAN_CLOCK_SKEW", timedelta(0))
    ends = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    authorization = ctx["owner"].authorize(ctx["f1"], mm=0.05, planned_end=ends)
    await _owner_says(ctx, 503, "lost")
    await _refused(ctx, authorization)
    await asyncio.sleep(2.2)

    async def the_lost_request_appears(_payload):
        ctx["owner"].requests[authorization] = {"id": "exec-lost", "key": "k0"}

    ctx["owner"].before = the_lost_request_appears
    assert await _refused(ctx, authorization) == (409, "plan_expired")
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_a_half_released_reservation_is_never_reused(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "2500")
    ends = datetime.now(UTC) + 6 * HOUR
    authorization = ctx["owner"].authorize(ctx["f1"], planned_end=ends.isoformat())
    await _owner_says(ctx, 503, "lost")
    await _refused(ctx, authorization)
    ctx["owner"].before, asked = None, len(ctx["owner"].asked)
    valve = next(r for r in await _rows(ctx, authorization) if r["resource_node_id"] == ctx["nv"])
    await ctx["admin"].execute(
        "SELECT transition_irrigation_reservation($1, $2, 'cancelled', 'test', NULL, $3)",
        ctx["tenant"],
        valve["reservation_id"],
        uuid4(),
    )
    assert await _refused(ctx, authorization) == (409, "AQUIFER_AUTOMATIC_RESERVATION_NOT_LIVE")
    assert len(ctx["owner"].asked) == asked
    # The rest is not held for ever: once no clock is inside the window it comes back.
    reads = _platform_reads(monkeypatch, ends + timedelta(seconds=60))
    assert await _refused(ctx, authorization) == (409, "AQUIFER_AUTOMATIC_RESERVATION_NOT_LIVE")
    reads.append(ends + timedelta(seconds=60, microseconds=1))
    await _owner_says(ctx, 409, {"detail": "plan_expired"})
    assert await _refused(ctx, authorization) == (409, "plan_expired")
    assert await _states(ctx, authorization) == ["cancelled", "cancelled"]


# ── the proof the last check before a publish asks for ───────────────────────────────────────
async def _preopen(ctx, authorization, *, tenant=None, user=None, **over):
    """As a pre-open route would ask: one read-only, repeatable-read tenant snapshot."""
    from api.irrigation_automatic_reservation import automatic_reservation_blocker

    ask = {
        "tenant_id": str(tenant or ctx["tenant"]),
        "dispatch_authorization_id": authorization,
        "field_id": ctx["f1"],
        "device_id": "valve-1",
        "duration_ms": 900_000,
    }
    async with ctx["pool"].acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, true)",
                str((user or _user(ctx)).tenant_id),
            )
            return await automatic_reservation_blocker(conn, **(ask | over))


async def test_the_preopen_proof_is_for_this_opening_only(auto):
    ctx = auto
    await _budget(ctx, "2500")
    never_asked = ctx["owner"].authorize(ctx["f1"])
    assert await _preopen(ctx, never_asked) == "automatic_well_reservation_required"
    authorization = await _dispatched(ctx)
    now = datetime.now(UTC)
    assert await _preopen(ctx, authorization) is None
    ends = datetime.fromisoformat(ctx["owner"].plans[authorization]["planned_end"])
    for over, reason in (
        ({"field_id": ctx["f2"]}, "automatic_well_reservation_not_for_this_opening"),
        ({"device_id": "valve-2"}, "automatic_well_reservation_not_for_this_opening"),
        ({"now": ends - 5 * MINUTE}, "automatic_well_reservation_outside_window"),
        ({"now": now - HOUR}, "automatic_well_reservation_outside_window"),
        ({"dispatch_authorization_id": "auth-other"}, "automatic_well_reservation_required"),
    ):
        assert await _preopen(ctx, authorization, **over) == reason, over
    stranger = _user({"tenant": uuid4()})
    assert await _preopen(ctx, authorization, user=stranger) is not None  # RLS, whatever is named
    assert await _states(ctx, authorization) == ["reserved", "reserved"]  # it changed nothing


async def _governed_valve(ctx) -> str:
    """A registered valve on f1, whose well has a fresh good sample and an EC limit."""
    device = f"cert-well-valve-{uuid4().hex}"
    await ctx["admin"].execute(
        "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id) "
        "VALUES ($1, $2, 'cert-valve', 'actuator', $3)",
        device,
        ctx["tenant"],
        ctx["f1"],
    )
    await ctx["admin"].execute(
        "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m = 3 WHERE id = $1",
        ctx["source"],
    )
    await _record(ctx, "1.2", certified=True, age=timedelta(days=1))
    return device


async def _open_on(ctx, authorization, device):
    return await _execute(
        ctx,
        authorization,
        target_id=device,
        command_payload={
            "device_id": device,
            "command": "open_valve",
            "payload": {
                "duration_sec": 900,
                "execution_plan_id": ctx["owner"].plans[authorization]["execution_plan_id"],
            },
        },
    )


async def test_a_signed_run_opens_on_its_own_hold_until_its_water_is_bad(auto):
    """The approved volume of a sealed run (ADR-0060) through the last check before a publish."""
    from api import irrigation_runtime_orchestrator as orchestrator

    ctx = auto
    device = await _governed_valve(ctx)
    await _areas(ctx, 50, "f1")
    await _budget(ctx, "1100")
    authorization = _sign(ctx, "f1", target=500, planned=499.2, actuator_device_id=device)
    ctx["owner"].plans[authorization]["required_resources"] = [{"target_id": device}]
    await _open_on(ctx, authorization, device)
    held = await _held_m3(ctx, authorization)
    assert len(held) == 2 and all(500 <= m3 < Decimal("500.01") for m3 in held)

    async def verdict(duration_ms=900_000, field="f1"):
        answer = await orchestrator.automatic_irrigation_preopen(
            actor=_user(ctx),
            field_id=ctx[field],
            device_id=device,
            duration_ms=duration_ms,
            execution_request_id=ctx["owner"].requests[authorization]["id"],
            dispatch_authorization_id=authorization,
            execution_plan_id=ctx["owner"].plans[authorization]["execution_plan_id"],
        )
        return answer["allowed"], answer["reason"]

    assert await verdict() == (True, None)
    longer_than_its_window = await verdict(23 * 3_600_000)
    assert longer_than_its_window == (False, "automatic_well_reservation_outside_window")
    with pytest.raises(HTTPException) as unknown:  # the valve moves the water of f1 only
        await verdict(field="f2")
    assert (unknown.value.status_code, unknown.value.detail) == (
        404,
        "actuator_field_binding_unavailable",
    )
    await _record(ctx, "9.9", certified=True)
    assert await verdict() == (False, "water_salinity_gate_blocked")
    assert await _held_m3(ctx, authorization) == held  # asking changes nothing
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


@pytest.mark.parametrize("assignment_change", ["validity_boundary", "source_id"])
async def test_governed_preopen_requires_held_water_and_current_quality(
    auto, monkeypatch, assignment_change
):
    from api import irrigation_runtime_orchestrator as orchestrator

    ctx = auto
    device = await _governed_valve(ctx)
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"], required_resources=[{"target_id": device}])
    await _open_on(ctx, authorization, device)

    async def verdict(authorization_id):
        return await orchestrator.automatic_irrigation_preopen(
            actor=_user(ctx),
            field_id=ctx["f1"],
            device_id=device,
            duration_ms=900_000,
            execution_request_id=ctx["owner"].requests[authorization]["id"],
            dispatch_authorization_id=authorization_id,
            execution_plan_id=ctx["owner"].plans[authorization]["execution_plan_id"],
        )

    approved = await verdict(authorization)
    assert (approved["allowed"], approved["reason"]) == (True, None)
    assert approved["dispatch_authorization_id"] == authorization
    for authorization_id in (None, ctx["owner"].authorize(ctx["f1"])):
        refused = await verdict(authorization_id)
        assert (refused["allowed"], refused["reason"]) == (
            False,
            "automatic_well_reservation_required",
        )

    monkeypatch.setenv(FLAG, "false")
    disabled = await verdict(authorization)
    assert (disabled["allowed"], disabled["reason"]) == (
        False,
        "automatic_well_reservation_required",
    )
    monkeypatch.setenv(FLAG, "true")
    read_reservation = orchestrator.automatic_reservation_blocker

    async def change_assignment_after_reservation(*args, **kwargs):
        reason = await read_reservation(*args, **kwargs)
        assert reason is None
        if assignment_change == "source_id":
            # Keep the validity interval unchanged so only the source identity check can refuse.
            await ctx["admin"].execute(
                "UPDATE field_irrigation_source_assignments SET water_source_id = $3 "
                "WHERE tenant_id = $1 AND field_id = $2",
                ctx["tenant"],
                ctx["f1"],
                ctx["other_source"],
            )
        else:
            await ctx["admin"].execute(
                "UPDATE field_irrigation_source_assignments SET valid_to = now() + interval '1 minute' "
                "WHERE tenant_id = $1 AND field_id = $2",
                ctx["tenant"],
                ctx["f1"],
            )
        return reason

    with monkeypatch.context() as during_reservation:
        during_reservation.setattr(
            orchestrator, "automatic_reservation_blocker", change_assignment_after_reservation
        )
        changed = await verdict(authorization)
    assert (changed["allowed"], changed["reason"]) == (
        False,
        "water_source_assignment_changes_in_horizon",
    )
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET water_source_id = $3, valid_to = NULL "
        "WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
        ctx["source"],
    )
    await _record(ctx, "9", certified=True)
    unsafe_water = await verdict(authorization)
    assert (unsafe_water["allowed"], unsafe_water["reason"]) == (
        False,
        "water_salinity_gate_blocked",
    )
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_the_preopen_proof_ends_with_the_reservation(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.record()
    assert await _states(ctx, authorization) == ["active", "active"]
    assert await _preopen(ctx, authorization) is None
    await run.metered(450)
    await run.record()
    assert await _preopen(ctx, authorization) == "automatic_well_reservation_settled"

    refused = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, 409, {"detail": "target_mismatch"})
    await _refused(ctx, refused)
    assert await _preopen(ctx, refused) == "automatic_well_reservation_required"


async def test_the_preopen_proof_needs_the_whole_path_and_the_same_well(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    moved = "UPDATE field_irrigation_source_assignments SET valid_to = $3 WHERE tenant_id = $1 AND field_id = $2"
    await ctx["admin"].execute(moved, ctx["tenant"], ctx["f1"], datetime.now(UTC) + MINUTE)
    assert await _preopen(ctx, authorization) == "automatic_well_reservation_source_changed"
    await ctx["admin"].execute(moved, ctx["tenant"], ctx["f1"], None)
    assert await _preopen(ctx, authorization) is None
    valve = next(r for r in await _rows(ctx, authorization) if r["resource_node_id"] == ctx["nv"])
    await ctx["admin"].execute(
        "SELECT transition_irrigation_reservation($1, $2, 'cancelled', 'test', NULL, $3)",
        ctx["tenant"],
        valve["reservation_id"],
        uuid4(),
    )
    assert await _preopen(ctx, authorization) == "automatic_well_reservation_not_live"


async def test_the_preopen_proof_refuses_an_opening_without_a_length(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    for duration in (0, -1):
        assert (
            await _preopen(ctx, authorization, duration_ms=duration)
            == "automatic_well_reservation_outside_window"
        )


async def test_a_second_well_is_a_change_of_source_for_the_proof_as_for_the_others(auto):
    ctx = auto
    await _budget(ctx, "2500")
    held = ctx["owner"].authorize(ctx["f2"])
    await _owner_says(ctx, 503, "lost")
    await _refused(ctx, held)
    ctx["owner"].before = None
    authorization = await _dispatched(ctx)
    for field in ("f1", "f2"):
        await _assign(ctx, field, ctx["other_source"])
    assert await _preopen(ctx, authorization) == "automatic_well_reservation_source_changed"
    assert await _refused(ctx, held) == (409, "AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION")
    run = await Run(ctx, authorization).start()
    await run.metered(450)
    assert (await run.record())["water_reservation"]["status"] == "held_source_changed"


# ── isolation ────────────────────────────────────────────────────────────────────────────────
async def test_another_tenant_neither_sees_nor_uses_nor_settles_the_reservation(auto):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    from api.irrigation_automatic_reservation import (
        release_proven_never_ran,
        settle_automatic_irrigation,
    )
    from api.platform_runtime import tenant_connection

    stranger = _user({"tenant": uuid4()})
    assert (await _refused(ctx, authorization, user=stranger))[0] == 404
    run = await Run(ctx, authorization).start("device_rejected", close=False)
    async with tenant_connection(stranger) as conn:
        assert await release_proven_never_ran(conn, tenant_id=str(stranger.tenant_id)) == []
        assert await release_proven_never_ran(conn, tenant_id=str(ctx["tenant"])) == []
        out = await settle_automatic_irrigation(
            conn,
            plan=run.plan,
            opened=True,
            reconciliation={"applied_volume_m3": 5},
            volume_quality="measured_meter",
        )
    assert out is None
    assert await _states(ctx, authorization) == ["reserved", "reserved"]


async def test_the_same_authorization_id_in_two_tenants_is_two_reservations(auto):
    """One id string, two tenants: neither the lock nor the key nor the rows are shared."""
    ctx = auto
    await _budget(ctx, "2500")
    other = await _seed_tenant(ctx["admin"], uuid4())
    other.update({k: ctx[k] for k in ("app", "admin", "approver", "period", "now", "route")})
    await _seed_governed_path(other, ("field", other["f1"]))
    await ctx["admin"].execute(
        "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, area_ha)"
        " VALUES ($1, $1, $2, 15.3, 44.2, 'wheat', 2)",
        other["f1"],
        other["tenant"],
    )
    await _budget(other, "2500")
    authorization = await _dispatched(ctx)
    mine = ctx["owner"].plans[authorization]
    first_request = ctx["owner"].requests.pop(authorization)
    ctx["owner"].plans[authorization] = {
        **mine,
        "tenant_id": str(other["tenant"]),
        "field_id": other["f1"],
        "target_zone_ids": [other["f1"]],
    }
    other["owner"] = ctx["owner"]
    out = await _execute(other, authorization)
    assert out["water_reservation"]["reused"] is False and first_request
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
    assert await _states(other, authorization) == ["reserved", "reserved"]


async def test_a_caller_without_the_farm_cannot_hold_its_water(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "2500")
    farm = f"farm-{uuid4().hex[:8]}"
    await ctx["admin"].execute(
        "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2)", farm, ctx["tenant"]
    )
    await ctx["admin"].execute("UPDATE fields SET farm_id=$2 WHERE field_id=$1", ctx["f1"], farm)
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "true")
    authorization = ctx["owner"].authorize(ctx["f1"])
    # The farm is asked first: the answer is the one for a decision that does not exist, and
    # neither the plan nor the water was looked at.
    assert await _refused(ctx, authorization) == (404, "decision not found")
    assert ctx["owner"].plan_reads == 0
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []

    async def unreachable(*_args, **_kw):
        raise HTTPException(502, detail="connect to decision-service:8000 refused")

    with monkeypatch.context() as down:
        from api import decision_service_client

        down.setattr(decision_service_client, "get_decision_agronomic_evidence", unreachable)
        answer = await _refused(ctx, authorization)
    assert answer == (503, "decision-service execution unavailable")
    await ctx["admin"].execute(
        "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
        " VALUES ($1, 'u-operator', $2, 'cert')",
        ctx["tenant"],
        farm,
    )
    # A plan of another decision and one that does not exist read the same.
    hidden = ctx["owner"].authorize(ctx["f2"])
    for plan_id in (ctx["owner"].plans[hidden]["execution_plan_id"], "plan-none"):
        answer = await _refused(ctx, authorization, execution_plan_id=plan_id)
        assert answer == (404, "dispatch authorization not found"), plan_id
    assert await _rows(ctx, authorization) == await _rows(ctx, hidden) == []
    assert (await _execute(ctx, authorization))["water_reservation"]["reused"] is False


# ── the other platform path, and the manual path beside this one ─────────────────────────────
@pytest.fixture
async def phase9_pool(auto):
    """Only the Phase 9 request may enter the platform caller role."""
    from tests_v9.platform_test_login import create_platform_test_login

    dsn, cleanup = await create_platform_test_login(APP_DSN)
    try:
        async with asyncpg.create_pool(dsn, min_size=1, max_size=1, statement_cache_size=0) as pool:
            assert not await pool.fetchval(
                "SELECT has_table_privilege(current_user, 'public.iot_command_dispatch', 'INSERT')"
            )
            yield pool
    finally:
        await cleanup()


async def test_the_phase9_queue_refuses_irrigation_of_a_well_field(auto, monkeypatch, phase9_pool):
    from types import SimpleNamespace

    from api import phase9_autonomous_farm_os as phase9

    ctx = auto
    well_field, dry_field = str(uuid4()), str(uuid4())
    await ctx["admin"].execute(
        "INSERT INTO field_irrigation_source_assignments (tenant_id, field_id, water_source_id,"
        " valid_from) VALUES ($1, $2, $3, now() - interval '1 day')",
        ctx["tenant"],
        well_field,
        ctx["source"],
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db_pool=phase9_pool)),
        headers={"x-tenant-id": str(ctx["tenant"])},
        state=SimpleNamespace(),
    )

    async def simulate(field, operation="apply_irrigation"):
        plan = {
            "status": "dispatch_ready",
            "execution_id": f"x-{uuid4().hex[:8]}",
            "field_id": field,
            "commands": [
                {
                    "command_id": "c1",
                    "target_id": "valve-1",
                    "idempotency_key": "i1",
                    "protocol": "mqtt",
                    "command": {"operation": operation},
                }
            ],
        }
        body = phase9.IotDispatchRequest(execution_plan=plan)
        await phase9.simulate_iot_dispatch(body, request)

    async def queued(field):
        return await ctx["admin"].fetchval(
            "SELECT count(*) FROM iot_command_dispatch WHERE field_id=$1", UUID(field)
        )

    with pytest.raises(HTTPException) as err:
        await simulate(well_field)
    assert (err.value.status_code, err.value.detail) == (
        409,
        "AQUIFER_IRRIGATION_REQUIRES_DISPATCH_AUTHORIZATION",
    )
    assert await queued(well_field) == 0
    await simulate(dry_field)
    await simulate(well_field, "create_manual_task")
    assert (await queued(dry_field), await queued(well_field)) == (1, 1)
    monkeypatch.setenv(FLAG, "false")
    await simulate(well_field)
    assert await queued(well_field) == 2


async def test_a_manual_run_beside_an_automatic_one_settles_its_own_reservation(auto, monkeypatch):
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    manual = _install(monkeypatch, ctx)
    execution = await _approved_and_started(manual, ctx, "f2")
    out = await _confirm(manual, ctx, execution, meter="500")
    assert out.aquifer_settlement["status"] == "settled"
    assert await _states(ctx, authorization) == ["reserved", "reserved"]
