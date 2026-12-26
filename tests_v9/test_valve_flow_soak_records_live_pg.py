"""A valve's measured flow and a field's soak have a recorded place an automatic run can read.

Live PostgreSQL (v321, ADR-0060) through the real platform routes and a real decision-service, both
as NOBYPASSRLS roles, and the database's own rules in raw SQL:

* soak and flow test recorded, approved and read by the dose source; withdrawn, refused by name;
* only a current irrigation specialty sets a soak or approves a test, and never one's own test,
  whatever SAHOOL_SPECIALTY_ENFORCE says; a role, a claim or a typed flow changes nothing;
* rejected, superseded, future-dated and implausible tests do not count, and a valve that got
  another actuator needs a new one;
* another tenant sees nothing; replays and concurrent writes leave one record each.

Same requirements and switch as tests_v9/test_automatic_run_source_live_pg.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import uuid

import pytest

from tests_v9.test_automatic_run_source_live_pg import (
    _WHY,
    BODIES,
    RUN_DAYS_AGO,
    SOURCE,
    UTC,
    _AutoFarm,
    asyncpg,
    decision_service,  # noqa: F401  (a fixture)
    flag,  # noqa: F401  (a fixture)
    switched_on,  # noqa: F401  (a fixture)
)
from tests_v9.test_irrigation_measured_evidence_journey_live_pg import APP_DSN

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]

ROOT = pathlib.Path(__file__).resolve().parents[1]
WHY = "clay loam, no runoff seen"
TABLE = "irrigation_commissioning_tests_v2"


@pytest.fixture(autouse=True)
def enforcement_off(monkeypatch):
    """The rules below hold with the platform-wide specialty switch in its default, off."""
    monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)


async def _equipment(farm, field, person="planner"):
    from api.irrigation_state_guard import recorded_run_equipment
    from api.platform_runtime import tenant_connection

    async with tenant_connection(farm.people[person]) as conn:
        return await recorded_run_equipment(conn, farm.tenant, field)


async def _proof(farm, field):
    evidence = (await _equipment(farm, field))["flow_evidence"]
    return evidence and evidence.get("test_id")


async def _count(farm, **where):
    keys = " AND ".join(f"{key} = ${n}" for n, key in enumerate(where, 2))
    return await farm.admin.fetchval(
        f"SELECT count(*) FROM {TABLE} WHERE tenant_id = $1::uuid AND {keys}",  # noqa: S608
        farm.tenant,
        *where.values(),
    )


async def _raw_flow_test(farm, field, valve, device, ended):
    """Fifteen measured minutes in raw SQL as the application's role: v321's trigger, no route."""
    by = farm.people["technician"].user_id
    async with farm.app_pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true),"
            " set_config('app.current_user_id', $2, true)",
            farm.tenant,
            by,
        )
        await conn.execute(
            f"INSERT INTO {TABLE} (test_id, tenant_id, field_id, system_id, test_type,"  # noqa: S608
            " outcome, tested_at, snapshot, content_digest, recorded_by, valve_id,"
            " actuator_device_id, measured_volume_m3, measured_duration_sec, instrument)"
            " VALUES ($1, $2::uuid, $3, $4, 'valve_flow', 'not_graded', $5, '{}', $6, $7,"
            " $8, $9, 60, 900, 'meter')",
            uuid.uuid4().hex,
            farm.tenant,
            field,
            f"valve:{valve}",
            ended,
            uuid.uuid4().hex * 2,
            by,
            valve,
            device,
        )


@contextlib.asynccontextmanager
async def _farm_scope_on(farm, monkeypatch, *places):
    """The operator's flag on (v287), and for each ``(field, people)`` a farm of its own that holds
    the field, if any, and that only those people were given. Yields the farms' ids."""
    ids = [f"farm-{uuid.uuid4().hex[:8]}" for _place in places]
    try:
        for place, (field, people) in zip(ids, places, strict=True):
            await farm.admin.execute(
                "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
                place,
                farm.tenant,
            )
            await farm.admin.execute(
                "UPDATE fields SET farm_id = $2 WHERE field_id = $1", field, place
            )
            await farm.admin.executemany(
                "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                " VALUES ($1::uuid, $2, $3, 'test')",
                [(farm.tenant, farm.people[person].user_id, place) for person in people],
            )
        monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
        yield ids
    finally:
        await farm.admin.execute(
            "UPDATE fields SET farm_id = NULL WHERE farm_id = ANY ($1::text[])", ids
        )
        for table in ("farm_access_grants", "farms"):
            await farm.admin.execute(
                f"DELETE FROM {table} WHERE farm_id = ANY ($1::text[])",  # noqa: S608
                ids,
            )


def _managers(farm, *names):
    """Managers of the tenant with no farm of their own: what a farm scope is about."""
    from core.canonical_schemas import UserRole, UserSchema

    for name in names:
        farm.people[name] = UserSchema(
            user_id=str(uuid.uuid4()), tenant_id=farm.tenant, role=UserRole.MANAGER, name_ar="u"
        )
    return names


# ── the whole path ───────────────────────────────────────────────────────────


async def test_recorded_then_accepted_then_withdrawn_then_refused_by_name(
    monkeypatch,
    decision_service,  # noqa: F811
):
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        field = await farm.ready_field(area_ha=4)
        await farm.root_policy()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        assert await farm.refused(field) == "automatic_valve_flow_unproven"
        test = await farm.flow_test(valve, approve=False)
        # The flow it gives, in both units: litres typed as cubic metres show here.
        assert (test["state"], test["flow_m3_h"]) == ("pending_approval", 240.0)
        assert test["flow_l_s"] == 66.667
        assert await farm.refused(field) == "automatic_valve_flow_unproven"
        done = await farm.record(
            "valve_flow_approval",
            record_id=test["record_id"],
            content_digest=test["content_digest"],
        )
        assert (done["state"], done["approved_by"]) == (
            "in_force",
            farm.people["agronomist"].user_id,
        )
        assert await farm.refused(field) == "automatic_soak_missing"
        soak = await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
        assert (soak["state"], soak["soak_sec"], soak["reason"]) == ("in_force", 300, WHY)

        approved = await farm.approved(field, automatic_execution=farm.window(field))
        source = approved["value"][SOURCE]
        assert (source["opening_count"], source["opening_duration_sec"]) == (22, 1745)
        assert (source["proven_flow_m3_h"], source["soak_sec"]) == (240.0, 300)
        flow, soaked = source["flow_evidence"], source["soak_evidence"]
        assert flow["kind"] == "commissioning_test"
        assert (flow["test_id"], flow["test_digest"]) == (test["record_id"], test["content_digest"])
        assert (flow["valve_id"], flow["actuator_device_id"]) == (valve, device)
        assert flow["recorded_by"] == farm.people["technician"].user_id
        assert flow["approved_by"] == farm.people["agronomist"].user_id
        assert (soaked["record_id"], soaked["reason"]) == (soak["record_id"], WHY)
        assert soaked["set_by"] == farm.people["agronomist"].user_id
        assert all(len(source[f"{body}_digest"]) == 64 for body in BODIES)
        assert (await farm.plan_run(approved))["state"] == "planned"

        gone = await farm.record(
            "withdrawal", record_id=soak["record_id"], reason="runoff seen now"
        )
        assert (gone["state"], gone["withdrawal_reason"]) == ("withdrawn", "runoff seen now")
        assert await farm.refused(field) == "automatic_soak_missing"
        await farm.record("withdrawal", record_id=test["record_id"], reason="the meter was faulty")
        assert await farm.refused(field) == "automatic_valve_flow_unproven"


def _ways_to_change(farm):
    """Everything a sealed run rests on, with how it stops being what was approved: name, action."""

    def withdraw(record):
        return farm.record("withdrawal", record_id=record["record_id"], reason="no longer true")

    def update(table, change, key, value):
        return farm.admin.execute(
            f"UPDATE {table} SET {change} WHERE {key} = $1",  # noqa: S608
            value,
        )

    return (
        (["flow_evidence"], lambda f, v, test, soak: withdraw(test)),
        (["soak_evidence"], lambda f, v, test, soak: withdraw(soak)),
        (
            ["valve", "flow_evidence"],
            lambda f, v, *_: update("irrigation_valves", "device_id = NULL", "valve_id", v),
        ),
        (["flow_evidence"], lambda f, v, *_: farm.flow_test(v, m3=50.0)),
        (
            ["soak_evidence"],
            lambda f, *_: farm.record("field_soak", field_id=f, soak_sec=900, reason=WHY),
        ),
        (["irrigated_area_ha"], lambda f, *_: update("fields", "area_ha = 5", "field_id", f)),
        (
            ["application_efficiency"],
            lambda f, *_: update("fields", "irrigation_efficiency_pct = 70", "field_id", f),
        ),
    )


async def test_a_run_whose_evidence_is_gone_is_not_approved(
    monkeypatch,
    decision_service,  # noqa: F811
):
    """Submitted while the evidence was in force, reviewed after it was not."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        await farm.root_policy()
        await farm.specialty("agronomist")
        sealed = []

        async def submitted(area_ha=4):
            field = await farm.ready_field(area_ha=area_ha)
            valve, _device = await farm.valve(field)
            test = await farm.flow_test(valve)
            soak = await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
            advice = await farm.advice(
                field, submit_to_decision=True, automatic_execution=farm.window(field)
            )
            queue = await farm.call("GET", "/api/v1/decisions/review-queue", person="reviewer")
            item = next(i for i in queue["items"] if i["decision_id"] == advice["decision_id"])
            value = json.loads(item["decision_value"])
            sealed.append(value[SOURCE])
            lineage = value["candidate_lineage_id"]

            async def review(expect, action="approve", tag="ok", person="reviewer"):
                body = {
                    "action": action,
                    "reason": "seen",
                    "candidate_lineage_id": lineage,
                    "decision_value_digest": item["decision_value_digest"],
                    "expected_state": "pending_approval",
                    "idempotency_key": f"{tag}-{advice['decision_id']}",
                    "policy_version": "p1",
                }
                path = f"/api/v1/decisions/{advice['decision_id']}/review"
                return await farm.call("POST", path, body, person=person, expect=expect)

            return field, valve, test, soak, review

        def withdraw(record):
            return farm.record("withdrawal", record_id=record["record_id"], reason="no longer true")

        for changed, change in _ways_to_change(farm):
            *facts, review = await submitted()
            await change(*facts)
            refused = (await review(409))["detail"]
            assert refused == {"error": "automatic_run_evidence_not_in_force", "changed": changed}
        await review(200, action="reject", tag="no")  # it can always be turned down

        # Nothing changed: approved. Sent again after a withdrawal, the owner's answer stands, since
        # the approval happened; what must stop then is the plan's opening, which nothing here does.
        _field, _valve, test, _soak, review = await submitted()
        await farm.flow_test(
            _valve, m3=61.0, approve=False
        )  # a test nobody approved changes nothing
        done = await review(200)
        await withdraw(test)
        assert (await review(200))["review_id"] == done["review_id"]

        # One opening uses no soak: none was sealed, so the one on record is no change, and
        # withdrawing it takes nothing from this run.
        for withdrawn in (False, True):
            *_facts, soak, review = await submitted(area_ha=0.12)
            assert (sealed[-1]["opening_count"], sealed[-1]["soak_evidence_digest"]) == (1, None)
            assert soak["state"] == "in_force"
            if withdrawn:
                await withdraw(soak)
            await review(200)

        # Farm scope on, specialties off: only a manager given the farm is told what changed. To
        # another one the decision does not exist, so its evidence is not looked at.
        monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)
        field, _valve, _test, soak, review = await submitted()
        await withdraw(soak)
        _managers(farm, "manager", "neighbour")
        own, other = (field, ("manager",)), (None, ("neighbour",))
        async with _farm_scope_on(farm, monkeypatch, own, other):
            unknown = await review(404, person="neighbour", tag="n")
            assert "not_in_force" not in json.dumps(unknown), unknown
            told = (await review(409, person="manager", tag="m"))["detail"]
            assert told == {
                "error": "automatic_run_evidence_not_in_force",
                "changed": ["soak_evidence"],
            }


class _Opening:
    """An approved, planned and authorised run, and the question the actuator asks before opening."""

    def __init__(self, farm, facts, plan):
        self.farm, self.facts = farm, facts
        self.plan_id, self.authorization = plan

    @classmethod
    async def ready(cls, farm, *, tested=None):
        field = await farm.ready_field(area_ha=4)
        valve, device = await farm.valve(field)
        test = await farm.flow_test(valve, ended=tested)
        soak = await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
        approved = await farm.approved(field, automatic_execution=farm.window(field))
        plan_id = (await farm.plan_run(approved))["execution_plan_id"]
        body = {
            "decision_id": approved["decision_id"],
            "review_id": approved["review_id"],
            "candidate_lineage_id": approved["candidate_lineage_id"],
            "policy_version": "p1",
            "weather_snapshot_id": "w",
            "resource_snapshot_id": "r",
            "idempotency_key": f"d-{uuid.uuid4().hex}",
        }
        path = f"/api/v1/execution-plans/{plan_id}/authorize-dispatch"
        allowed = await farm.call("POST", path, body)
        self = cls(
            farm, (field, valve, test, soak), (plan_id, allowed["dispatch_authorization_id"])
        )
        self.device = device
        return self

    async def ask(self, **over):
        from api import irrigation_runtime_orchestrator as orchestrator

        said = {
            "field_id": self.facts[0],
            "device_id": self.device,
            "duration_ms": 1_745_000,
            "execution_request_id": "exec-1",
            "dispatch_authorization_id": self.authorization,
            "execution_plan_id": self.plan_id,
            "run_opening": 2,
            **over,
        }
        verdict = await orchestrator.automatic_irrigation_preopen(
            actor=self.farm.people["planner"], **said
        )
        assert verdict["allowed"] is (verdict["reason"] is None)
        # The actuator accepts an answer about exactly what it asked, and nothing it did not name.
        named = {key: value for key, value in said.items() if value is not None}
        assert {key: verdict.get(key) for key in named} == named
        assert not {key for key, value in said.items() if value is None} & verdict.keys() - {
            "execution_request_id"
        }
        return verdict["reason"]


@pytest.fixture
def water_is_fine(monkeypatch):
    """The water's own checks have their own tests; here they allow, and say how often asked."""
    from api import irrigation_runtime_orchestrator as orchestrator

    asked = []

    async def allows(_conn, **about):
        if about.get("opening_duration_ms"):  # not the advice's own look at the water
            asked.append(about)

    monkeypatch.setattr(orchestrator, "water_quality_action_blocker", allows)
    return asked


async def test_no_opening_once_what_the_run_rests_on_has_changed(
    monkeypatch,
    water_is_fine,
    decision_service,  # noqa: F811
):
    """Approved while everything was in force; before each opening the records are read again."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        await farm.root_policy()
        await farm.specialty("agronomist")
        for number, (_changed, change) in enumerate(_ways_to_change(farm), 1):
            run = await _Opening.ready(farm)
            assert await run.ask() is None
            assert len(water_is_fine) == number
            await change(*run.facts)
            assert await run.ask() == "automatic_run_evidence_changed", _changed
        assert len(water_is_fine) == number  # a refusal is final: the water was not asked again


async def test_a_run_is_not_stopped_by_the_measurement_of_its_own_openings(
    monkeypatch,
    water_is_fine,
    decision_service,  # noqa: F811
):
    """Opening 1 is the valve's newest metered run; it is no reason against opening 2 of its run."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        await farm.root_policy()
        await farm.specialty("agronomist")
        tested = dt.datetime.now(UTC) - dt.timedelta(days=RUN_DAYS_AGO + 2)
        run = await _Opening.ready(farm, tested=tested)
        field = run.facts[0]
        own = await farm.metered_run(field, run.device, plan_id=run.plan_id)
        assert own["volume_quality"] == "measured_meter", own
        assert (await _equipment(farm, field))["flow_evidence"]["kind"] == "metered_run"
        assert await run.ask() is None
        # Measured by anything else, it is a newer proof than the one that was approved.
        await farm.metered_run(field, run.device, days_ago=RUN_DAYS_AGO - 1)
        assert await run.ask() == "automatic_run_evidence_changed"


async def test_only_the_run_that_was_authorised_may_open(
    monkeypatch,
    water_is_fine,
    decision_service,  # noqa: F811
):
    from fastapi import HTTPException

    async with _AutoFarm(monkeypatch, decision_service) as farm:
        await farm.root_policy()
        await farm.specialty("agronomist")
        run, other = [await _Opening.ready(farm) for _ in range(2)]
        not_in_force = "automatic_run_not_in_force"
        assert await run.ask(execution_plan_id=other.plan_id) == not_in_force
        assert await run.ask(dispatch_authorization_id=other.authorization) == not_in_force
        assert await run.ask(dispatch_authorization_id=None) == not_in_force
        assert await run.ask(field_id=other.facts[0], device_id=other.device) == not_in_force

        async def unanswered(**over):
            with pytest.raises(HTTPException) as failed:
                await run.ask(**over)
            assert failed.value.status_code == 503
            return failed.value.detail

        for over in ({"execution_plan_id": "plan-unknown"}, {"execution_plan_id": None}):
            assert await unanswered(**over) == "water_preopen_unavailable"

        # An actuator that does not know runs names no opening. The plan it names is looked at as a
        # run's only while one may open; a plan it does not name holds the valve, since the opening
        # may be of a proposal read from the water ledger.
        old = {"execution_plan_id": None, "run_opening": None}
        assert await unanswered(**old) == "water_preopen_unavailable"
        assert await run.ask(run_opening=None) is None
        monkeypatch.setenv("AUTOMATIC_IRRIGATION_RUNNER_ENABLED", "1")
        assert await unanswered(**old) == "water_preopen_unavailable"
        assert await run.ask(run_opening=None) == not_in_force
        assert await run.ask() is None

        # The decision was replaced or its approval taken back: the plan no longer stands on it.
        from api import decision_service_client

        real = decision_service_client.get_execution_plan_state
        for change, answer in (
            ({"bound": False}, not_in_force),
            ({"bound": None}, not_in_force),
            ({"operation_type": "irrigation"}, not_in_force),
            ({"operation_type": " Automatic_Irrigation "}, None),
        ):

            async def said(*args, _change=change, **kwargs):
                return {**await real(*args, **kwargs), **_change}

            monkeypatch.setattr(decision_service_client, "get_execution_plan_state", said)
            assert await run.ask() == answer, change
            if change == {"operation_type": "irrigation"}:  # an ordinary plan is not held by it
                assert await run.ask(run_opening=None) is None
        for source in (None, {}, {"valve_id": run.facts[1]}):

            async def older(*args, _source=source, **kwargs):
                return {**await real(*args, **kwargs), "automatic_run_source": _source}

            monkeypatch.setattr(decision_service_client, "get_execution_plan_state", older)
            assert await unanswered() == "water_preopen_unavailable"

        async def silent(*_args, **_kwargs):
            await asyncio.sleep(30)

        monkeypatch.setattr(decision_service_client, "get_execution_plan_state", silent)
        assert await unanswered() == "water_preopen_unavailable"


async def test_the_valve_list_shows_what_counts_and_what_waits(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")

        async def listed():
            rows = await farm.call("GET", "/api/v1/irrigation/valves")
            return next(row for row in rows if row["valve_id"] == valve)

        row = await listed()
        assert row["flow_test"] is row["flow_test_waiting"] is row["field_soak"] is None
        first = await farm.flow_test(valve)
        second = await farm.flow_test(valve, m3=61.0, approve=False)
        await farm.record("field_soak", field_id=field, soak_sec=120, reason=WHY)
        row = await listed()
        assert row["flow_test"]["record_id"] == first["record_id"]
        # What the approver needs to see, the digest to send back included.
        assert row["flow_test_waiting"] == second
        assert row["field_soak"]["soak_sec"] == 120


# ── who may write ────────────────────────────────────────────────────────────


async def test_only_a_current_specialist_sets_the_soak_or_approves(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        soak = {"field_id": field, "soak_sec": 300, "reason": WHY}
        missing = {"error": "specialty_required", "specialty": "irrigation"}
        # Neither the owner of the farm nor the role named agronomist is enough.
        for person in ("planner", "agronomist", "technician"):
            assert await farm.record("field_soak", person=person, expect=403, **soak) == missing
        test = await farm.flow_test(valve, approve=False)
        seen = {"record_id": test["record_id"], "content_digest": test["content_digest"]}
        assert await farm.record("valve_flow_approval", expect=403, **seen) == missing
        # A claim in the body is not a source of authority.
        await farm.record("field_soak", expect=422, **soak, specialties=["irrigation"])
        assert await _count(farm, test_type="field_soak") == 0

        await farm.specialty("agronomist")
        first = await farm.record("field_soak", **soak)
        await farm.specialty("technician")
        own = await farm.record("valve_flow_approval", person="technician", expect=403, **seen)
        assert own == {"error": "sod_self_approval_refused"}
        await farm.specialty("agronomist", revoke=True)
        assert await farm.record("field_soak", expect=403, **soak) == missing
        why = {"record_id": first["record_id"], "reason": "changed my mind"}
        assert await farm.record("withdrawal", expect=403, **why) == missing
        assert await farm.record("valve_flow_approval", expect=403, **seen) == missing
        assert await _count(farm, test_type="field_soak") == 1
        assert await _proof(farm, field) is None
        # Whoever recorded a test may take it back alone; a third person may not.
        back = {"record_id": test["record_id"], "reason": "misread the meter"}
        assert await farm.record("withdrawal", person="planner", expect=403, **back) == missing
        done = await farm.record("withdrawal", person="technician", **back)
        assert done["state"] == "withdrawn"


async def test_a_viewer_and_a_worker_cannot_write_and_bad_requests_are_refused(monkeypatch):
    from core.canonical_schemas import UserRole

    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")
        agronomist = farm.people["agronomist"]
        for role in (UserRole.VIEWER, UserRole.WORKER):
            agronomist.role = role
            await farm.record("field_soak", expect=403, field_id=field, soak_sec=1, reason=WHY)
        agronomist.role = UserRole.AGRONOMIST
        path = "/api/v1/irrigation/engineering/commissioning/certificates"
        soak = {"field_id": field, "soak_sec": 1, "reason": WHY}
        body = {"record": "field_soak", **soak}
        no_key = await farm.call("POST", path, body, person="agronomist", expect=400)
        assert no_key["detail"] == {"error": "idempotency_key_required"}
        for bad in (
            {"soak_sec": -1},
            {"soak_sec": 86401},
            {"soak_sec": 1.5},
            {"soak_sec": True},
            {"soak_sec": "300"},
            {"reason": "short"},
            {"reason": " " * 20},
        ):
            await farm.record("field_soak", expect=422, **{**soak, **bad})
        good = {
            "valve_id": valve,
            "measured_volume_m3": 60.0,
            "duration_sec": 900,
            "instrument": "meter",
            "tested_at": dt.datetime.now(UTC).isoformat(),
        }
        late = (dt.datetime.now(UTC) + dt.timedelta(minutes=5)).isoformat()
        for bad in (
            {"flow_m3_h": 240.0},  # a typed flow is not accepted, not even beside a measurement
            {"measured_volume_m3": 0},
            {"measured_volume_m3": True},
            {"duration_sec": 59},
            {"duration_sec": 86401},
            {"tested_at": "2026-12-20T10:00:00"},
            {"instrument": "  "},
        ):
            await farm.record("valve_flow_test", expect=422, **good | bad)
        for bad, code in (
            ({"tested_at": late}, "valve_flow_test_in_the_future"),
            ({"measured_volume_m3": 300.0}, "valve_flow_test_implausible"),
            ({"measured_volume_m3": 0.01}, "valve_flow_test_implausible"),
        ):
            assert await farm.record("valve_flow_test", expect=422, **good | bad) == {"error": code}
        assert await _count(farm, tenant_id=uuid.UUID(farm.tenant)) == 0


async def test_what_the_database_cannot_take_is_refused_by_name(monkeypatch):
    from api import irrigation_commissioning_runtime as runtime

    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")
        good = {
            "valve_id": valve,
            "measured_volume_m3": 60.0,
            "duration_sec": 900,
            "instrument": "meter",
            "tested_at": dt.datetime.now(UTC).isoformat(),
        }
        soak = {"field_id": field, "soak_sec": 1, "reason": WHY}
        unstorable = {"error": "value_not_storable"}
        for record, body in (
            ("field_soak", {**soak, "reason": "clay loam\0, no runoff"}),
            ("field_soak", {**soak, "field_id": "f\0"}),
            ("valve_flow_test", {**good, "instrument": "met\0er"}),
            ("valve_flow_test", {**good, "valve_id": "v\0"}),
            ("withdrawal", {"record_id": "r\0", "reason": WHY}),
            ("valve_flow_approval", {"record_id": "r\0", "content_digest": "0" * 64}),
        ):
            assert await farm.record(record, expect=422, **body) == unstorable, (record, body)
        for early in ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00+14:00"):
            await farm.record("valve_flow_test", expect=409, **{**good, "tested_at": early})
        assert await _count(farm, tenant_id=uuid.UUID(farm.tenant)) == 0

        # 999.99999999999984 m3/h: it is kept to the last digit, not rounded past the limit.
        edge = await farm.record(
            "valve_flow_test",
            **{**good, "measured_volume_m3": 16.666666666666664, "duration_sec": 60},
        )
        assert edge["measured_volume_m3"] == 16.666666666666664
        kept = await farm.admin.fetchval(
            f"SELECT measured_volume_m3::text FROM {TABLE} WHERE test_id = $1",  # noqa: S608
            edge["record_id"],
        )
        assert kept == "16.666666666666664"

        # The database's clock decides, also when this server's clock runs ahead of it.
        class Ahead(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + dt.timedelta(minutes=10)

        monkeypatch.setattr(runtime, "datetime", Ahead)
        soon = (dt.datetime.now(UTC) + dt.timedelta(minutes=5)).isoformat()
        late = await farm.record("valve_flow_test", expect=422, **{**good, "tested_at": soon})
        assert late == {"error": "valve_flow_test_in_the_future"}

        # Whatever else the database refuses, for instance a change between the read and the write.
        monkeypatch.setattr(runtime, "tested_flow_m3_h", lambda *_: 1)
        body = {**good, "measured_volume_m3": 300.0}
        refused = await farm.record("valve_flow_test", expect=409, **body)
        assert refused == {"error": "commissioning_record_refused_by_the_database"}


# ── which record counts ──────────────────────────────────────────────────────


async def test_the_newest_approved_test_counts_and_an_older_one_never_returns(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        now = dt.datetime.now(UTC)
        old = await farm.flow_test(valve, ended=now - dt.timedelta(days=9))
        new = await farm.flow_test(valve, ended=now - dt.timedelta(days=2), m3=50.0)
        assert await _proof(farm, field) == new["record_id"]
        # Approved last, but it was measured before the newest: superseded on arrival.
        await farm.flow_test(valve, ended=now - dt.timedelta(days=5), m3=70.0)
        assert await _proof(farm, field) == new["record_id"]
        # A test nobody approved, and one its recorder took back, change nothing.
        await farm.flow_test(valve, m3=80.0, approve=False)
        wrong = await farm.flow_test(valve, m3=90.0, approve=False)
        await farm.record(
            "withdrawal",
            person="technician",
            record_id=wrong["record_id"],
            reason="wrong valve read",
        )
        assert await _proof(farm, field) == new["record_id"]
        refused = await farm.record(
            "valve_flow_approval",
            expect=409,
            record_id=wrong["record_id"],
            content_digest=wrong["content_digest"],
        )
        assert refused == {"error": "commissioning_record_withdrawn"}
        # The newest withdrawn: nothing older comes back, neither a test nor a metered run. Somebody
        # measured again after that run, perhaps because the valve was changed. A newer run counts.
        await farm.record("withdrawal", record_id=new["record_id"], reason="the pump was throttled")
        assert await _proof(farm, field) is None
        assert (await _equipment(farm, field))["flow_evidence"] is None
        await farm.metered_run(field, device, days_ago=3)
        assert (await _equipment(farm, field))["flow_evidence"] is None
        await farm.metered_run(field, device, days_ago=1)
        assert (await _equipment(farm, field))["flow_evidence"]["kind"] == "metered_run"
        latest = await farm.flow_test(valve, m3=62.0)
        assert await _proof(farm, field) == latest["record_id"]
        assert old["state"] == "in_force"


async def test_the_newest_soak_counts_and_withdrawing_it_leaves_none(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field, other = await farm.ready_field(), await farm.ready_field()
        await farm.specialty("agronomist")

        async def soak(of=field):
            evidence = (await _equipment(farm, of))["soak_evidence"]
            return evidence and evidence["soak_sec"]

        first = await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
        second = await farm.record("field_soak", field_id=field, soak_sec=0, reason=WHY)
        assert (await soak(), await soak(other)) == (0, None)
        await farm.record("withdrawal", record_id=first["record_id"], reason="no longer true")
        assert await soak() == 0
        await farm.record("withdrawal", record_id=second["record_id"], reason="no longer true")
        assert await soak() is None
        third = await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
        assert await soak() == 300
        newest = await farm.record("field_soak", field_id=field, soak_sec=600, reason=WHY)
        await farm.record("withdrawal", record_id=newest["record_id"], reason="no longer true")
        # The third one was never withdrawn, and it does not answer for the one that was.
        assert third["state"] == "in_force"
        assert await soak() is None
        wrong = await farm.record(
            "valve_flow_approval",
            expect=409,
            record_id=first["record_id"],
            content_digest=first["content_digest"],
        )
        assert wrong == {"error": "field_soak_needs_no_approval"}


async def test_another_actuator_or_field_voids_the_proof_even_if_it_comes_back(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field, elsewhere = await farm.ready_field(), await farm.ready_field()
        valve, device = await farm.valve(field)
        spare_valve, spare = await farm.valve(elsewhere)
        await farm.specialty("agronomist")
        await farm.metered_run(field, device)
        test = await farm.flow_test(valve)
        waiting = await farm.flow_test(valve, approve=False)
        assert await _proof(farm, field) == test["record_id"]

        async def bind(column, value):
            sql = f"UPDATE irrigation_valves SET {column} = $2 WHERE valve_id = $1"  # noqa: S608
            await farm.admin.execute(sql, valve, value)

        await bind("name", "renamed")
        assert await _proof(farm, field) == test["record_id"]
        await farm.admin.execute("DELETE FROM irrigation_valves WHERE valve_id = $1", spare_valve)
        await bind("device_id", spare)
        assert (await _equipment(farm, field))["flow_evidence"] is None
        await bind("device_id", device)
        # The same actuator again: neither the test nor the metered run spoke of this fitting.
        assert (await _equipment(farm, field))["flow_evidence"] is None
        refused = await farm.record(
            "valve_flow_approval",
            expect=409,
            record_id=waiting["record_id"],
            content_digest=waiting["content_digest"],
        )
        assert refused == {"error": "commissioning_record_valve_changed"}
        stale = await farm.record(
            "valve_flow_test",
            person="technician",
            expect=409,
            valve_id=valve,
            measured_volume_m3=60.0,
            duration_sec=900,
            instrument="meter",
            tested_at=dt.datetime.now(UTC).isoformat(),  # it ended now, but began before the change
        )
        assert stale == {"error": "valve_changed_since_test"}
        # Nobody can turn the clock back.
        await bind("binding_changed_at", None)
        assert await _proof(farm, field) is None
        clock = "SELECT binding_changed_at FROM irrigation_valves WHERE valve_id = $1"
        assert await farm.admin.fetchval(clock, valve) is not None
        await bind("field_id", elsewhere)
        assert (await _equipment(farm, elsewhere))["flow_evidence"] is None


async def test_a_valve_moved_to_another_field_and_back_has_no_proof(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field, elsewhere = await farm.ready_field(), await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        await farm.metered_run(field, device)
        test = await farm.flow_test(valve)
        assert await _proof(farm, field) == test["record_id"]
        for where in (elsewhere, field):
            await farm.admin.execute(
                "UPDATE irrigation_valves SET field_id = $2 WHERE valve_id = $1", valve, where
            )
        assert (await _equipment(farm, field))["flow_evidence"] is None
        await farm.record("withdrawal", record_id=test["record_id"], reason="valve was moved")
        assert (await _equipment(farm, field))["flow_evidence"] is None


async def test_a_metered_run_alone_does_not_outlive_the_actuators_replacement(monkeypatch):
    """No flow test here: only the time of the change stands between the old run and the new fit."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        assert (await _equipment(farm, field))["flow_evidence"]["valve_id"] == valve
        for fitted in (None, device):  # taken off, and put back: perhaps on another valve body
            await farm.admin.execute(
                "UPDATE irrigation_valves SET device_id = $2 WHERE valve_id = $1", valve, fitted
            )
        assert (await _equipment(farm, field))["flow_evidence"] is None


async def test_a_valve_registered_again_starts_without_proof(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        await farm.metered_run(field, device)
        now = dt.datetime.now(UTC)
        ended = now - dt.timedelta(hours=2)
        old = await farm.flow_test(valve, ended=ended)
        assert await _proof(farm, field) == old["record_id"]
        await farm.admin.execute("DELETE FROM irrigation_valves WHERE valve_id = $1", valve)
        await farm.valve(field, valve=valve, device=device)
        await farm.stands_since(valve, now - dt.timedelta(hours=1))
        assert (await _equipment(farm, field))["flow_evidence"] is None
        too_early = await farm.flow_test(valve, ended=ended, approve=False, expect=409)
        assert too_early == {"error": "valve_registered_after_test"}
        again = await farm.flow_test(valve)
        assert await _proof(farm, field) == again["record_id"]


async def test_a_test_made_before_the_valve_was_registered_is_no_proof(monkeypatch):
    """Nobody can say what stood there before the row: not even an approved test speaks for it."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        now = dt.datetime.now(UTC)
        ended = now - dt.timedelta(days=100)
        test = await farm.flow_test(valve, ended=ended)
        assert await _proof(farm, field) == test["record_id"]
        started = ended - dt.timedelta(seconds=900)
        # The row was made while the water ran, and exactly when it began: no proof either way.
        for since, proven in (
            (now, False),
            (started + dt.timedelta(seconds=450), False),
            (started, False),
            (started - dt.timedelta(microseconds=1), True),
        ):
            await farm.stands_since(valve, since)
            assert (await _proof(farm, field) == test["record_id"]) is proven, since
            listed = await farm.call("GET", "/api/v1/irrigation/valves")
            state = next(row for row in listed if row["valve_id"] == valve)["flow_test"]["state"]
            assert state == ("in_force" if proven else "valve_changed")
            name = {"error": "valve_registered_after_test"}
            expect = 200 if proven else 409
            answer = await farm.flow_test(valve, ended=ended, approve=False, expect=expect)
            assert proven or answer == name, answer


async def test_the_database_itself_refuses_a_test_begun_before_the_row_or_the_rebind(monkeypatch):
    """The trigger alone, in raw SQL: what the route would have refused never becomes a row."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        ended = dt.datetime.now(UTC) - dt.timedelta(minutes=1)
        started, tick = ended - dt.timedelta(seconds=900), dt.timedelta(microseconds=1)

        year = dt.timedelta(days=365)
        for created, rebound, taken in (
            (started - year, None, True),
            (started, None, False),
            (started - tick, None, True),
            (started - year, started, False),
            (started - year, started - tick, True),
            (started, started - year, False),  # whichever of the two is later
        ):
            await farm.stands_since(valve, created, rebound)
            if taken:
                await _raw_flow_test(farm, field, valve, device, ended)
                continue
            with pytest.raises(asyncpg.CheckViolationError, match="present actuator"):
                await _raw_flow_test(farm, field, valve, device, ended)


async def test_a_flow_test_waits_for_whoever_is_changing_the_valve(monkeypatch):
    """The valve's actuator is being changed and the change is not committed: neither the trigger
    alone nor the route may decide by the actuator that is on its way out."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        _elsewhere, another = await farm.valve(await farm.ready_field())
        binds = "UPDATE irrigation_valves SET device_id = $2 WHERE valve_id = $1"

        async def in_sql():
            ended = dt.datetime.now(UTC) - dt.timedelta(minutes=1)
            try:
                await _raw_flow_test(farm, field, valve, device, ended)
            except asyncpg.CheckViolationError as exc:
                assert "present actuator" in str(exc)
                return "refused"
            return "recorded"

        async def by_the_route():
            ended = dt.datetime.now(UTC) - dt.timedelta(minutes=1)
            answer = await farm.flow_test(valve, ended=ended, approve=False, expect=expect)
            assert expect == 200 or answer == {"error": "valve_changed_since_test"}, answer
            return "recorded" if expect == 200 else "refused"

        async def waits_for(writer, task):
            """True once the database itself says that a session is held up by the writer's."""
            async with asyncio.timeout(20):
                while not task.done():
                    if await farm.admin.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity"
                        " WHERE datname = current_database() AND $1 = ANY (pg_blocking_pids(pid)))",
                        writer.get_server_pid(),
                    ):
                        return True
                    await asyncio.sleep(0.01)
            return False

        for record in (in_sql, by_the_route):
            for bound, commits in (
                ([another], False),  # thought better of: the test is of the valve as it stands
                ([another], True),
                ([device], True),  # it stands as another now, and gets its first one back
                ([None, device], True),  # off and on again: the same actuator, a new binding
            ):
                expect = 409 if commits else 200
                before = await _count(farm, field_id=field)
                async with farm.app_pool.acquire() as writer:
                    change = writer.transaction()
                    await change.start()
                    task = None
                    try:
                        await writer.execute(
                            "SELECT set_config('app.current_tenant', $1, true)", farm.tenant
                        )
                        for to in bound:
                            assert await writer.execute(binds, valve, to) == "UPDATE 1"
                        task = asyncio.create_task(record())
                        waited = await waits_for(writer, task)
                    finally:
                        await (change.commit() if commits else change.rollback())
                        said = await asyncio.gather(*[task] if task else [], return_exceptions=True)
                case = (record.__name__, bound, commits)
                assert (waited, said) == (True, ["refused" if commits else "recorded"]), case
                assert await _count(farm, field_id=field) == before + (not commits), case
                assert await _proof(farm, field) is None
            await farm.stands_since(valve, dt.datetime.now(UTC) - dt.timedelta(days=365))


async def test_a_session_cannot_put_its_own_tables_before_the_guard(monkeypatch):
    """A temporary table is found before the real one unless ``pg_temp`` is named last. Each case is
    a new session of the application's role that first makes the table it wants the guard to read:
    what is refused without that table is refused with it."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        technician = farm.people["technician"].user_id
        own = (await farm.flow_test(valve, approve=False))["record_id"]
        ended = dt.datetime.now(UTC) - dt.timedelta(minutes=1)
        await farm.stands_since(valve, ended)  # after the test below began

        async def insert(shadow, **changes):
            row = {
                "test_id": uuid.uuid4().hex,
                "tenant_id": uuid.UUID(farm.tenant),
                "field_id": field,
                "system_id": f"valve:{valve}",
                "test_type": "valve_flow",
                "outcome": "not_graded",
                "tested_at": ended,
                "snapshot": "{}",
                "content_digest": uuid.uuid4().hex * 2,
                "recorded_by": technician,
                **changes,
            }
            marks = ", ".join(f"${n}" for n in range(1, len(row) + 1))
            conn = await asyncpg.connect(APP_DSN)
            try:
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, false),"
                    " set_config('app.current_user_id', $2, false)",
                    farm.tenant,
                    technician,
                )
                if shadow:
                    assert await conn.execute(f"CREATE TEMP TABLE {shadow}") == "SELECT 1"
                await conn.execute(
                    f"INSERT INTO public.{TABLE} ({', '.join(row)}) VALUES ({marks})",  # noqa: S608
                    *row.values(),
                )
            finally:
                await conn.close()

        measured = {
            "valve_id": valve,
            "actuator_device_id": device,
            "measured_volume_m3": 60,
            "measured_duration_sec": 900,
            "instrument": "meter",
        }
        approval = {"record_event": "approved", "refers_to_test_id": own}
        soak = {"test_type": "field_soak", "field_id": "nowhere", "soak_sec": 300, "reason": WHY}
        old_valve = (
            "irrigation_valves AS SELECT valve_id, tenant_id, field_id, device_id,"
            " timestamptz '2000-01-01' AS created_at, binding_changed_at"
            f" FROM public.irrigation_valves WHERE valve_id = '{valve}'"  # noqa: S608
        )
        by_another = (
            f"{TABLE} AS SELECT test_id, tenant_id, field_id, system_id, test_type, record_event,"  # noqa: S608
            " refers_to_test_id, 'somebody else' AS recorded_by"
            f" FROM public.{TABLE} WHERE test_id = '{own}'"
        )
        a_field = (
            "fields AS SELECT 'nowhere' AS field_id, tenant_id"
            f" FROM public.fields WHERE field_id = '{field}'"  # noqa: S608
        )
        accepted = []
        for shadow, changes, refusal in (
            (old_valve, measured, "not this valve with its present actuator"),
            (by_another, approval, "the recorder cannot approve it"),
            (a_field, soak, "field not found"),
        ):
            for made in (None, shadow):
                try:
                    await insert(made, **changes)
                    accepted.append((refusal, "with the table" if made else "without it"))
                except asyncpg.PostgresError as exc:
                    assert refusal in str(exc)
        assert accepted == []


async def test_every_function_v321_makes_looks_in_pg_temp_last(monkeypatch):
    sql = (ROOT / "migrations/v321_valve_flow_and_field_soak_records.sql").read_text(
        encoding="utf-8"
    )
    made = re.findall(r"^CREATE (?:OR REPLACE )?FUNCTION (\w+)", sql, re.M)
    assert len(made) == 2
    async with _AutoFarm(monkeypatch) as farm:
        rows = await farm.admin.fetch(
            "SELECT proname, proconfig FROM pg_proc WHERE proname = ANY($1::text[])", made
        )
    last = ["search_path=pg_catalog, public, pg_temp"]
    assert {row["proname"]: row["proconfig"] for row in rows} == dict.fromkeys(made, last)


async def test_no_writer_chooses_since_when_a_valve_stands(monkeypatch):
    """The application's own role in raw SQL, under RLS: whatever date it sends, a test made before
    the row, or before the row was put back, is no proof."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        now, day = dt.datetime.now(UTC), dt.timedelta(days=1)

        async def write(*statements):
            async with farm.app_pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true),"
                    " set_config('app.current_user_id', $2, true)",
                    farm.tenant,
                    farm.people["technician"].user_id,
                )
                for sql, *values in statements:
                    done = await conn.execute(sql, *values)
                    assert not done.endswith(" 0"), sql  # RLS hid the row: nothing was tried

        async def times(of=valve):
            return await farm.admin.fetchrow(
                "SELECT created_at, binding_changed_at FROM irrigation_valves WHERE valve_id = $1",
                of,
            )

        async def too_early(ended):
            answer = await farm.flow_test(valve, ended=ended, approve=False, expect=409)
            assert answer == {"error": "valve_registered_after_test"}
            assert await _proof(farm, field) is None

        delete = ("DELETE FROM irrigation_valves WHERE valve_id = $1", valve)
        insert = (
            "INSERT INTO irrigation_valves"
            " (valve_id, tenant_id, name, field_id, device_id, created_at, binding_changed_at)"
            " VALUES ($1, $2::uuid, 'again', $3, $4, $5, $6)"
        )
        row = (valve, uuid.UUID(farm.tenant), field, device)

        # An UPDATE, alone or through an upsert, does not make a 30-day-old valve older.
        since = now - 30 * day
        await farm.stands_since(valve, since)
        await too_early(now - 40 * day)
        older = "UPDATE irrigation_valves SET created_at = $2 WHERE valve_id = $1"
        upsert = insert + " ON CONFLICT (valve_id) DO UPDATE SET created_at = EXCLUDED.created_at"
        for statement in ((older, valve, now - 90 * day), (upsert, *row, now - 90 * day, None)):
            await write(statement)
            assert tuple(await times()) == (since, None)
            await too_early(now - 40 * day)

        # Taken out and put back under the same name, dated as before: it starts without proof.
        proof = await farm.flow_test(valve, ended=now - 10 * day)
        assert await _proof(farm, field) == proof["record_id"]
        started = await farm.admin.fetchval("SELECT clock_timestamp()")
        await write(delete, (insert, *row, now - 90 * day, now + 90 * day))
        created, rebound = await times()
        assert started < created < await farm.admin.fetchval("SELECT clock_timestamp()")
        assert rebound is None  # new, not changed: a rollback need not remember it
        await too_early(now - 10 * day)
        await too_early(now)

        # A transaction opened long before the insert does not lend it its own start.
        async with farm.app_pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", farm.tenant)
            await conn.execute(*delete)
            between = await farm.admin.fetchval("SELECT clock_timestamp()")
            await conn.execute(insert, *row, now, None)
        assert (await times())["created_at"] > between

        # Another valve of the same field and actuator does not inherit the proof with the name.
        await farm.stands_since(valve, since)
        proof = await farm.flow_test(valve, ended=now - 5 * day)
        assert await _proof(farm, field) == proof["record_id"]
        spare = (f"{valve}-b", *row[1:])
        await write((insert, *spare, now, None))
        await farm.stands_since(spare[0], since)
        name = "UPDATE irrigation_valves SET valve_id = $2 WHERE valve_id = $1"
        await write(delete, (name, spare[0], valve))
        assert await _proof(farm, field) is None
        assert (await times())["binding_changed_at"] > between


async def test_the_real_routes_leave_a_valves_times_as_they_were(monkeypatch):
    """Registered: the row's time is the database's. Opened and closed: nothing moves."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        _other, device = await farm.valve(field)
        clock = "SELECT clock_timestamp()"
        times = "SELECT created_at, binding_changed_at FROM irrigation_valves WHERE valve_id = $1"
        await farm.admin.execute("DELETE FROM irrigation_valves WHERE valve_id = $1", _other)
        before = await farm.admin.fetchval(clock)
        body = {"name": "north valve", "field_id": field, "device_id": device}
        path = "/api/v1/irrigation/valves"
        valve = (await farm.call("POST", path, body, expect=201))["valve_id"]
        created, rebound = await farm.admin.fetchrow(times, valve)
        assert before < created < await farm.admin.fetchval(clock)
        assert rebound is None
        for status in ("open", "closed"):
            await farm.call("POST", f"{path}/{valve}/state", {"status": status})
            assert tuple(await farm.admin.fetchrow(times, valve)) == (created, None)
        # The first test that begins after the row, by the database's smallest step, counts.
        await farm.specialty("agronomist")
        began = created - dt.timedelta(minutes=20)
        await farm.stands_since(valve, began)
        for step, expect in ((0, 409), (1, 200)):
            ended = began + dt.timedelta(seconds=900, microseconds=step)
            answer = await farm.flow_test(valve, ended=ended, approve=False, expect=expect)
        assert answer["state"] == "pending_approval"


async def test_a_metered_run_counts_from_its_exact_limits_and_after_the_binding(monkeypatch):
    from shared.automatic_irrigation_run import FLOW_RUN_MIN_M3, FLOW_RUN_MIN_MINUTES

    async with _AutoFarm(monkeypatch) as farm:
        for minutes, m3, counts in (
            (FLOW_RUN_MIN_MINUTES, FLOW_RUN_MIN_M3, True),
            (FLOW_RUN_MIN_MINUTES - 0.05, 40.0, False),
            (30, FLOW_RUN_MIN_M3 - 0.01, False),
        ):
            field = await farm.ready_field()
            valve, device = await farm.valve(field)
            await farm.metered_run(field, device, minutes=minutes, m3=m3)
            run = await farm.admin.fetchrow(
                "SELECT actual_start_at, actual_runtime_minutes, snapshot->>'actual_volume_m3' AS m3"
                " FROM canonical_as_applied_irrigation_truths t JOIN as_applied_irrigation_runs r"
                " ON r.id = t.run_id WHERE r.field_id = $1",
                field,
            )
            assert float(run["actual_runtime_minutes"]) == pytest.approx(minutes)
            assert float(run["m3"]) == pytest.approx(m3)
            found = (await _equipment(farm, field))["flow_evidence"]
            assert (found is not None) is counts, (minutes, m3, found)
            if not counts:
                continue
            start, year = run["actual_start_at"], dt.timedelta(days=365)
            tick = dt.timedelta(microseconds=1)
            for created, rebound, proven in (
                (start, None, False),
                (start - tick, None, True),
                (start - year, start, False),
                (start - year, start - tick, True),
            ):
                await farm.stands_since(valve, created, rebound)
                found = (await _equipment(farm, field))["flow_evidence"]
                assert (found is not None) is proven, (created, rebound)


async def test_a_test_older_than_its_limit_is_stale_and_does_not_hand_over_to_older_proof(
    monkeypatch,
    decision_service,  # noqa: F811
):
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        field = await farm.ready_field()
        await farm.root_policy()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        now = dt.datetime.now(UTC)
        await farm.flow_test(valve, ended=now - dt.timedelta(days=180))
        assert await farm.refused(field) == "automatic_valve_flow_evidence_stale"
        await farm.flow_test(valve, ended=now - dt.timedelta(days=40))
        approved = await farm.approved(field, automatic_execution=farm.window(field))
        assert approved["value"][SOURCE]["soak_evidence_digest"] is None  # a single opening
        # A newer metered run that is itself too old: the 40-day-old test does not answer for it.
        await farm.metered_run(field, device, days_ago=31, m3=100.0)
        assert await farm.refused(field) == "automatic_valve_flow_evidence_stale"


# ── isolation, replay, concurrency ───────────────────────────────────────────


async def test_another_tenant_reads_and_writes_nothing(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm, _AutoFarm(monkeypatch) as other:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")
        test = await farm.flow_test(valve, approve=False)
        soak = await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
        # The other tenant's specialist, on the platform's pool of that tenant.
        await other.specialty("agronomist")
        assert (
            await other.record("field_soak", expect=404, field_id=field, soak_sec=1, reason=WHY)
        ) is not None
        ended = dt.datetime.now(UTC).isoformat()
        measured = {"measured_volume_m3": 60.0, "duration_sec": 900, "instrument": "meter"}
        for record, body in (
            ("valve_flow_test", {"valve_id": valve, "tested_at": ended, **measured}),
            ("withdrawal", {"record_id": soak["record_id"], "reason": "not my field at all"}),
            (
                "valve_flow_approval",
                {"record_id": test["record_id"], "content_digest": test["content_digest"]},
            ),
        ):
            assert (await other.record(record, expect=404, **body))["error"].endswith("not_found")
        rows = await other.call("GET", "/api/v1/irrigation/valves")
        assert rows == []
        seen = await _equipment(other, field)
        assert (seen["soak_evidence"], seen["flow_evidence"]) == (None, None)
        assert await _count(other, tenant_id=uuid.UUID(other.tenant)) == 0
        assert (await _equipment(farm, field))["soak_evidence"]["soak_sec"] == 300


async def test_a_replay_writes_once_and_a_key_belongs_to_one_request_of_one_person(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")
        key = str(uuid.uuid4())
        body = {"field_id": field, "soak_sec": 300, "reason": WHY}
        first = await farm.record("field_soak", key=key, **body)
        assert await farm.record("field_soak", key=key, **body) == first
        await farm.record("field_soak", key=key, expect=409, **{**body, "soak_sec": 301})
        # Somebody without the specialty does not get the specialist's answer by its key.
        await farm.record("field_soak", key=key, person="technician", expect=409, **body)
        assert await _count(farm, test_type="field_soak") == 1

        test = await farm.flow_test(valve, approve=False)
        seen = {"record_id": test["record_id"], "content_digest": test["content_digest"]}
        wrong = await farm.record(
            "valve_flow_approval", expect=409, **{**seen, "content_digest": "0" * 64}
        )
        assert wrong == {"error": "commissioning_record_differs_from_the_one_shown"}
        done = await farm.record("valve_flow_approval", **seen)
        again = await farm.record("valve_flow_approval", **seen)  # another key, same decision
        assert again == done
        assert await _count(farm, record_event="approved") == 1
        await farm.record("withdrawal", record_id=test["record_id"], reason="the first reason")
        twice = await farm.record("withdrawal", record_id=test["record_id"], reason="a second one")
        assert twice["withdrawal_reason"] == "the first reason"
        assert await _count(farm, record_event="withdrawn") == 1


async def test_a_replay_tells_what_the_record_is_now(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")
        keys = [str(uuid.uuid4()) for _ in range(3)]
        test = await farm.flow_test(valve, approve=False, key=keys[0])
        seen = {"record_id": test["record_id"], "content_digest": test["content_digest"]}
        approved = await farm.record("valve_flow_approval", key=keys[1], **seen)
        assert await farm.record("valve_flow_approval", key=keys[1], **seen) == approved
        soak = {"field_id": field, "soak_sec": 300, "reason": WHY}
        told = await farm.record("field_soak", key=keys[2], **soak)
        gone = await farm.record("withdrawal", record_id=test["record_id"], reason="meter was off")
        await farm.record("withdrawal", record_id=told["record_id"], reason="runoff seen")
        again = await farm.record("valve_flow_approval", key=keys[1], **seen)
        assert again == gone and again["state"] == "withdrawn"
        assert (again["approved_by"], again["withdrawal_reason"]) == (
            approved["approved_by"],
            "meter was off",
        )
        assert (await farm.record("field_soak", key=keys[2], **soak))["state"] == "withdrawn"
        assert await _count(farm, record_event="approved") == 1

        other = await farm.flow_test(valve)
        assert other["state"] == "in_force"
        key = str(uuid.uuid4())
        seen = {"record_id": other["record_id"], "content_digest": other["content_digest"]}
        await farm.record("valve_flow_approval", key=key, **seen)
        await farm.admin.execute(
            "UPDATE irrigation_valves SET device_id = NULL WHERE valve_id = $1", valve
        )
        moved = await farm.record("valve_flow_approval", key=key, **seen)
        assert moved["state"] == "valve_changed"


async def test_a_replay_shows_nothing_of_a_farm_its_sender_lost(monkeypatch):
    """Farm scope on (v287): the key opens the record only for whoever may still see its field."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        await farm.specialty("agronomist")
        grant = "UPDATE farm_access_grants SET is_active = $2 WHERE farm_id = $1"
        people = ("agronomist", "technician")
        async with _farm_scope_on(farm, monkeypatch, (field, people)) as (place,):
            soak = {"field_id": field, "soak_sec": 300, "reason": WHY}
            measured = {
                "valve_id": valve,
                "measured_volume_m3": 60.0,
                "duration_sec": 900,
                "instrument": "meter",
                "tested_at": dt.datetime.now(UTC).isoformat(),
            }
            sent = [("field_soak", "agronomist", soak), ("valve_flow_test", "technician", measured)]
            sent = [(*request, str(uuid.uuid4())) for request in sent]
            first = [await farm.record(r, person=p, key=k, **body) for r, p, body, k in sent]
            seen = {key: first[1][key] for key in ("record_id", "content_digest")}
            sent.append(("valve_flow_approval", "agronomist", seen, str(uuid.uuid4())))
            first.append(await farm.record(sent[2][0], key=sent[2][3], **seen))
            first[1] = first[2]  # the same test, approved since

            for active in (True, False, True):
                await farm.admin.execute(grant, place, active)
                for (record, person, body, key), told in zip(sent, first, strict=True):
                    expect = 200 if active else 404
                    answer = await farm.record(
                        record, person=person, key=key, expect=expect, **body
                    )
                    if active:
                        assert answer == told
                    else:
                        assert answer == {"error": "commissioning_record_not_found"}


async def test_only_a_manager_of_the_fields_own_farm_approves_or_withdraws(monkeypatch):
    """Farm scope on (v287), two managers of one tenant with the same specialty: the one of another
    farm changes nothing here, with the record's id and digest in hand."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        for name in _managers(farm, "manager", "neighbour"):
            await farm.specialty(name)
        own, other = (field, ("technician", "manager")), (None, ("neighbour",))
        async with _farm_scope_on(farm, monkeypatch, own, other):
            test = await farm.flow_test(valve, approve=False)
            soak = await farm.record(
                "field_soak", person="manager", field_id=field, soak_sec=300, reason=WHY
            )
            seen = {key: test[key] for key in ("record_id", "content_digest")}
            for record, body, state in (
                ("valve_flow_approval", seen, "in_force"),
                ("withdrawal", {"record_id": test["record_id"], "reason": WHY}, "withdrawn"),
                ("withdrawal", {"record_id": soak["record_id"], "reason": WHY}, "withdrawn"),
            ):
                before = await _count(farm, field_id=field)
                refused = await farm.record(record, person="neighbour", expect=404, **body)
                assert refused == {"error": "commissioning_record_not_found"}
                assert await _count(farm, field_id=field) == before
                done = await farm.record(record, person="manager", **body)
                assert (done["record_id"], done["state"]) == (body["record_id"], state)
                assert await _count(farm, field_id=field) == before + 1


async def test_a_farm_scope_refuses_a_record_before_anything_else_is_told(monkeypatch):
    """Farm scope on (ADR-0053): a field with no farm is visible to every manager and only the owner
    writes on it; a valve, field or record of another farm answers as an unknown one does."""
    async with _AutoFarm(monkeypatch) as farm:
        homeless, foreign = await farm.ready_field(), await farm.ready_field()
        managers = _managers(farm, "manager", "neighbour")
        for name in (*managers, "reviewer"):
            await farm.specialty(name)

        async def requests(field):
            valve, _device = await farm.valve(field)
            test = await farm.flow_test(valve, approve=False)
            soak = await farm.record(
                "field_soak", person="reviewer", field_id=field, soak_sec=300, reason=WHY
            )
            measured = {
                "valve_id": valve,
                "measured_volume_m3": 60.0,
                "duration_sec": 900,
                "instrument": "meter",
                "tested_at": dt.datetime.now(UTC).isoformat(),
            }
            shown = {key: test[key] for key in ("record_id", "content_digest")}
            return [
                ("valve_flow_test", measured, "valve_id"),
                ("field_soak", {"field_id": field, "soak_sec": 60, "reason": WHY}, "field_id"),
                ("valve_flow_approval", shown, "record_id"),
                ("withdrawal", {"record_id": soak["record_id"], "reason": WHY}, "record_id"),
            ]

        on_homeless, on_foreign = await requests(homeless), await requests(foreign)
        # The refusal comes first: whether this valve has an actuator is the other farm's to know.
        await farm.admin.execute(
            "UPDATE irrigation_valves SET device_id = NULL WHERE valve_id = $1",
            on_foreign[0][1]["valve_id"],
        )
        own, other = (None, ("manager",)), (foreign, ("neighbour",))
        async with _farm_scope_on(farm, monkeypatch, own, other):
            for record, body, name in on_foreign:
                before = await _count(farm, field_id=foreign)
                refused = await farm.record(record, person="manager", expect=404, **body)
                unknown = await farm.record(
                    record, person="manager", expect=404, **{**body, name: "no-such"}
                )
                assert refused == unknown, record
                assert await _count(farm, field_id=foreign) == before
            for record, body, _name in on_homeless:
                before = await _count(farm, field_id=homeless)
                refused = await farm.record(record, person="manager", expect=403, **body)
                assert refused["reason_code"] == "farm_access_denied", refused
                assert await _count(farm, field_id=homeless) == before
                await farm.record(record, person="reviewer", **body)
                assert await _count(farm, field_id=homeless) == before + 1


async def test_concurrent_writes_leave_one_approval_and_one_newest_soak(monkeypatch):
    from api.irrigation_commissioning_runtime import (
        FieldSoakRequest,
        RecordWithdrawalRequest,
        ValveFlowApprovalRequest,
        store_commissioning_record,
    )

    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        for person in ("agronomist", "reviewer"):
            await farm.specialty(person)
        specialists = [farm.people["agronomist"], farm.people["reviewer"]]

        async def at_once(requests):
            keys = [str(uuid.uuid4()) for _ in requests]
            return await asyncio.gather(
                *(
                    store_commissioning_record(specialists[n % 2], request, key)
                    for n, (request, key) in enumerate(zip(requests, keys, strict=True))
                ),
                return_exceptions=True,
            )

        soaks = [
            FieldSoakRequest(record="field_soak", field_id=field, soak_sec=60 * n, reason=WHY)
            for n in range(6)
        ]
        written = await at_once(soaks)
        newest = await farm.admin.fetchrow(
            f"SELECT soak_sec, test_id FROM {TABLE} WHERE field_id = $1"  # noqa: S608
            " ORDER BY record_seq DESC LIMIT 1",
            field,
        )
        assert len({record.record_id for record in written}) == 6
        evidence = (await _equipment(farm, field))["soak_evidence"]
        assert (evidence["soak_sec"], evidence["record_id"]) == tuple(newest)

        for _ in range(4):
            test = await farm.flow_test(valve, approve=False)
            approval = ValveFlowApprovalRequest(
                record="valve_flow_approval",
                record_id=test["record_id"],
                content_digest=test["content_digest"],
            )
            out = await at_once([approval, approval, approval])
            assert {record.approved_by for record in out} == {out[0].approved_by}
            where = {"refers_to_test_id": test["record_id"]}
            assert await _count(farm, record_event="approved", **where) == 1
            # An approval racing a withdrawal: whatever the order, the test does not count.
            test = await farm.flow_test(valve, approve=False)
            approval = approval.model_copy(
                update={"record_id": test["record_id"], "content_digest": test["content_digest"]}
            )
            stop = RecordWithdrawalRequest(
                record="withdrawal", record_id=test["record_id"], reason="stopped at once"
            )
            await at_once([approval, stop])
            assert await _proof(farm, field) != test["record_id"]


async def test_one_key_sent_twice_at_the_same_moment_writes_once(monkeypatch):
    from api.irrigation_commissioning_runtime import FieldSoakRequest, store_commissioning_record

    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        await farm.specialty("agronomist")
        soak = FieldSoakRequest(record="field_soak", field_id=field, soak_sec=300, reason=WHY)
        key, person = str(uuid.uuid4()), farm.people["agronomist"]
        out = await asyncio.gather(
            *(store_commissioning_record(person, soak, key) for _ in range(3))
        )
        assert len({record.record_id for record in out}) == 1
        assert await _count(farm, test_type="field_soak") == 1


# ── the database refuses the same things without the route ───────────────────


async def test_the_database_holds_the_rules_on_its_own(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm, _AutoFarm(monkeypatch) as other:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        test = await farm.flow_test(valve, approve=False)
        technician, agronomist = (
            farm.people[name].user_id for name in ("technician", "agronomist")
        )
        ended = dt.datetime.now(UTC) - dt.timedelta(minutes=1)

        async def insert(*, by=agronomist, tenant=farm.tenant, session_tenant=None, **changes):
            row = {
                "test_id": uuid.uuid4().hex,
                "tenant_id": uuid.UUID(tenant),
                "field_id": field,
                "system_id": f"valve:{valve}",
                "test_type": "valve_flow",
                "outcome": "not_graded",
                "tested_at": ended,
                "snapshot": "{}",
                "content_digest": uuid.uuid4().hex * 2,
                "recorded_by": by,
                **changes,
            }
            marks = ", ".join(f"${n}" for n in range(1, len(row) + 1))
            async with farm.app_pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true),"
                    " set_config('app.current_user_id', $2, true)",
                    session_tenant or tenant,
                    by,
                )
                await conn.execute(
                    f"INSERT INTO {TABLE} ({', '.join(row)}) VALUES ({marks})",  # noqa: S608
                    *row.values(),
                )

        measured = {
            "valve_id": valve,
            "actuator_device_id": device,
            "measured_volume_m3": 60,
            "measured_duration_sec": 900,
            "instrument": "meter",
        }
        soak = {
            "test_type": "field_soak",
            "system_id": f"field:{field}",
            "soak_sec": 300,
            "reason": WHY,
        }
        approval = {"record_event": "approved", "refers_to_test_id": test["record_id"]}
        await insert(**measured)
        await insert(**soak)
        check, privilege = asyncpg.CheckViolationError, asyncpg.InsufficientPrivilegeError
        for error, changes in (
            (privilege, {**measured, "recorded_by": technician}),  # somebody else's name
            (privilege, {**measured, "recorded_by": None}),
            (check, {**measured, "tested_at": dt.datetime.now(UTC) + dt.timedelta(hours=1)}),
            (check, {**measured, "actuator_device_id": "another"}),
            (check, {**measured, "valve_id": "another"}),
            (check, {**measured, "field_id": "another"}),
            (check, {**measured, "measured_volume_m3": 300}),
            (check, {**measured, "measured_volume_m3": 0}),
            (check, {**measured, "measured_volume_m3": None}),
            (check, {**measured, "measured_duration_sec": 0}),
            (check, {**measured, "measured_duration_sec": None}),
            (check, {**measured, "instrument": " "}),
            (check, {**measured, "outcome": "pass"}),
            (check, {**measured, "record_event": "certified"}),
            (check, {**measured, "test_type": "flow", "outcome": "not_graded"}),
            (check, {**soak, "soak_sec": None}),
            (check, {**soak, "soak_sec": -1}),
            (check, {**soak, "soak_sec": 86401}),
            (check, {**soak, "reason": None}),
            (check, {**soak, "field_id": "another"}),
            (privilege, {**approval, "by": technician}),  # one's own test
            (check, {**approval, "refers_to_test_id": None}),
            (check, {**approval, "refers_to_test_id": "missing"}),
            (check, {**approval, "system_id": "valve:another"}),
            (check, {**approval, "test_type": "field_soak"}),
            (check, {**approval, "record_event": "withdrawn"}),  # without a reason
        ):
            with pytest.raises(error):
                await insert(**changes)
        # Another tenant's session: its own rows only, and never about this tenant's test or valve.
        with pytest.raises(asyncpg.PostgresError):
            await insert(session_tenant=other.tenant, **soak)
        for changes in (measured, soak, approval):
            with pytest.raises(check):
                await insert(tenant=other.tenant, **changes)

        await insert(**approval)
        with pytest.raises(asyncpg.UniqueViolationError):
            await insert(**approval)
        await insert(**{**approval, "record_event": "withdrawn", "reason": "the meter was off"})
        late = await farm.flow_test(valve, approve=False)
        gone = {"refers_to_test_id": late["record_id"], "record_event": "withdrawn"}
        await insert(**gone, reason="the meter was off")
        with pytest.raises(check):
            await insert(**{**gone, "record_event": "approved"})
        # Append-only, for the table's owner too.
        for sql in (
            f"UPDATE {TABLE} SET soak_sec = 1 WHERE tenant_id = '{farm.tenant}'",  # noqa: S608
            f"DELETE FROM {TABLE} WHERE tenant_id = '{farm.tenant}'",  # noqa: S608
            f"TRUNCATE {TABLE} CASCADE",
        ):
            with pytest.raises(asyncpg.PostgresError, match="append-only"):
                await farm.admin.execute(sql)
        flags = await farm.admin.fetchrow(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = $1", TABLE
        )
        assert tuple(flags) == (True, True)


async def test_the_limits_in_the_migration_are_the_limits_in_the_contract(monkeypatch):
    from shared import automatic_irrigation_run as contract

    async with _AutoFarm(monkeypatch) as farm:
        defined = await farm.admin.fetch(
            "SELECT conname, pg_get_constraintdef(oid) AS sql FROM pg_constraint"
            " WHERE conname LIKE 'chk_commissioning%v321'"
        )
        strip = str.maketrans("", "", "()")
        checks = {
            row["conname"]: row["sql"].replace("::numeric", "").translate(strip) for row in defined
        }
        flow, soak = (checks[f"chk_commissioning_{k}_v321"] for k in ("valve_flow", "field_soak"))
        (short, long), (low, high) = contract.FLOW_TEST_SEC, contract.FLOW_TEST_M3_H
        words = f"{flow} ".replace("\n", " ")
        for limit in (f">= {short} ", f"<= {long} ", f">= {low} ", f"<= {high} "):
            assert limit in words, (limit, flow)
        assert "soak_sec >= 0" in soak and f"soak_sec <= {contract.MAX_SOAK_SEC}" in soak


async def _forget_records(farm):
    await farm.admin.execute("SET LOCAL session_replication_role = replica")
    await farm.admin.execute(
        f"DELETE FROM {TABLE} WHERE test_type IN ('valve_flow', 'field_soak')"  # noqa: S608
    )
    await farm.admin.execute("SET LOCAL session_replication_role = origin")


async def test_a_database_without_v321_reads_nothing_and_says_so(monkeypatch):
    """The code may arrive before the migration, and after its rollback."""
    from api import irrigation_commissioning_runtime as runtime

    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        await farm.specialty("agronomist")
        down = (ROOT / "migrations/v321_valve_flow_and_field_soak_records.down.sql").read_text(
            encoding="utf-8"
        )
        body = down.replace("BEGIN;", "", 1).replace("COMMIT;", "")
        await farm.record("field_soak", field_id=field, soak_sec=300, reason=WHY)
        # A valve nobody changed since it was registered stands in no rollback's way.
        plain = {"name": "plain valve", "field_id": (await farm.ready_field())}
        await farm.call("POST", "/api/v1/irrigation/valves", plain, expect=201)
        with pytest.raises(asyncpg.RaiseError, match="rollback refused"):
            async with farm.admin.transaction():
                await farm.admin.execute(body)

        # A valve's change of actuator is not forgotten either, even with no record left.
        rebound = "UPDATE irrigation_valves SET device_id = NULL WHERE valve_id = $1"

        class Undo(Exception):
            pass

        with pytest.raises(Undo):
            async with farm.admin.transaction():
                await _forget_records(farm)
                await farm.admin.execute(rebound, valve)
                with pytest.raises(asyncpg.RaiseError, match="change of actuator, field or name"):
                    async with farm.admin.transaction():
                        await farm.admin.execute(body)
                raise Undo

        # As the owner, inside a transaction that is rolled back: the real reader on the old schema.
        with pytest.raises(Undo):
            async with farm.admin.transaction():
                await _forget_records(farm)
                await farm.admin.execute(body)
                from api.irrigation_state_guard import recorded_run_equipment

                seen = await recorded_run_equipment(farm.admin, farm.tenant, field)
                assert seen["flow_evidence"]["kind"] == "metered_run"
                assert seen["soak_evidence"] is None
                assert await farm.admin.fetchval(runtime._RECORDS_MIGRATED_SQL) is False
                raise Undo
        monkeypatch.setattr(runtime, "_RECORDS_MIGRATED_SQL", "SELECT false")
        named = await farm.record("field_soak", expect=503, field_id=field, soak_sec=1, reason=WHY)
        assert named == {"error": "commissioning_records_not_migrated"}


async def test_a_rollback_waits_for_a_change_under_way_before_it_checks(monkeypatch):
    """A valve rebound but not committed yet is a change the rollback would erase unseen."""
    down = (ROOT / "migrations/v321_valve_flow_and_field_soak_records.down.sql").read_text(
        encoding="utf-8"
    )
    body = down.replace("BEGIN;", "", 1).replace("COMMIT;", "")
    async with _AutoFarm(monkeypatch) as farm:
        valve, _device = await farm.valve(await farm.ready_field())
        other = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        undo = other.transaction()
        await undo.start()
        try:
            # Leave nothing but the change under way to stop this rollback, which never commits.
            await other.execute("SET LOCAL session_replication_role = replica")
            await other.execute(
                f"DELETE FROM {TABLE} WHERE test_type IN ('valve_flow', 'field_soak')"  # noqa: S608
            )
            await other.execute(
                "UPDATE irrigation_valves SET binding_changed_at = NULL"
                " WHERE binding_changed_at IS NOT NULL AND valve_id <> $1",
                valve,
            )
            await other.execute("SET LOCAL session_replication_role = origin")
            pid = other.get_server_pid()
            async with farm.admin.transaction():
                await farm.admin.execute(
                    "UPDATE irrigation_valves SET device_id = NULL WHERE valve_id = $1", valve
                )
                rollback = asyncio.create_task(other.execute(body))
                for _ in range(200):
                    if await farm.admin.fetchval("SELECT pg_blocking_pids($1) <> '{}'", pid):
                        break
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("the rollback did not wait")
            with pytest.raises(asyncpg.RaiseError, match="change of actuator, field or name"):
                await rollback
        finally:
            await undo.rollback()
            await other.close()


async def test_the_digest_covers_what_the_row_says(monkeypatch):
    """A row changed behind the trigger's back no longer matches the digest it was approved by."""
    from api.irrigation_commissioning_runtime import _digest

    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, _device = await farm.valve(field)
        test = await farm.flow_test(valve, approve=False)
        row = await farm.admin.fetchrow(
            f"SELECT * FROM {TABLE} WHERE test_id = $1",  # noqa: S608
            test["record_id"],
        )
        said = json.loads(row["snapshot"])
        assert _digest(said) == row["content_digest"] == test["content_digest"]
        for key in ("valve_id", "actuator_device_id", "measured_duration_sec", "recorded_by"):
            assert said[key] == row[key]
        assert said["measured_volume_m3"] == float(row["measured_volume_m3"])
