"""A person signs an automatic run's numbers, and only those numbers can be planned (ADR-0060).

Live PostgreSQL through the real platform routes, the real as-applied producer (the valve's metered
run) and a real decision-service process on its own database, both as NOBYPASSRLS roles:

* the platform seals the run from records and decision-service accepts exactly that plan;
* every record that is missing, or belongs to another tenant, is a refusal with a name;
* a header, the creator and the policy bridge cannot approve a run;
* nothing opens a valve from such a plan.

Simulated: weather-service and soil-service, as in the journey harness.

Requires TEST_DATABASE_URL (restricted role) and TEST_DATABASE_ADMIN_URL.
AUTOMATIC_RUN_SOURCE_CERTIFICATION_REQUIRED=1 turns every skip into a failure.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import uuid

import pytest

# Switch read before any import (test_certification_switch_precedes_importorskip).
_CERTIFICATION_REQUIRED = os.getenv("AUTOMATIC_RUN_SOURCE_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
    import httpx
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    httpx = pytest.importorskip("httpx")

from test_manual_irrigation_reservation_live_pg import manual_live  # noqa: E402

from tests_v9.test_agronomic_settings_live_pg import farm_of, forget  # noqa: E402
from tests_v9.test_automatic_as_applied_producer_live_pg import (  # noqa: E402
    Live,
    _local_noon,
    _platform,
)
from tests_v9.test_irrigation_measured_evidence_journey_live_pg import (  # noqa: E402
    _WHY,
    APP_DSN,
    TOKEN,
    UTC,
    _Farm,
    decision_service,  # noqa: F401  (a fixture)
)

if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        "AUTOMATIC_RUN_SOURCE_CERTIFICATION_REQUIRED=1 but the live database is unusable: " + _WHY
    )
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]

FLAG = "AUTOMATIC_IRRIGATION_RUN_ENABLED"
SOURCE = "automatic_execution_source"
BODIES = ("flow_evidence", "soak_evidence", "water_truth")
RUN_DAYS_AGO = 5  # before the ledger's anchor


@pytest.fixture(scope="module", autouse=True)
def switched_on():
    """Set before the decision-service process starts: it reads the flag from its environment."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(FLAG, "1")
        yield


class _AutoFarm(_Farm):
    """A farm whose people sign their requests, with one metered valve on a small field."""

    async def __aenter__(self):
        await super().__aenter__()
        from core.canonical_schemas import UserRole, UserSchema

        for name in ("technician", "agronomist"):
            self.people[name] = UserSchema(
                user_id=str(uuid.uuid4()),
                tenant_id=self.tenant,
                role=UserRole.MANAGER if name == "technician" else UserRole.AGRONOMIST,
                name_ar="u",
            )
        return self

    async def specialty(self, person, *, revoke=False):
        """The tenant owner grants or revokes the irrigation specialty, in the real store (v317)."""
        from api.platform_runtime import tenant_connection
        from api.routers import rbac

        write = rbac.revoke_specialty if revoke else rbac.grant_specialty
        async with tenant_connection(self.people["planner"]) as conn:
            subject = self.people[person].user_id
            await write(conn, self.people["planner"], subject, "irrigation", reason="lab 2026-12")

    async def record(self, record, *, person="agronomist", expect=200, key=None, **body):
        """One commissioning record through the platform's route."""
        self.platform.headers["Idempotency-Key"] = key or str(uuid.uuid4())
        path = "/api/v1/irrigation/engineering/commissioning/certificates"
        try:
            answer = await self.call(
                "POST", path, {"record": record, **body}, person=person, expect=expect
            )
        finally:
            self.platform.headers.pop("Idempotency-Key", None)
        return answer if expect == 200 else answer.get("detail")

    async def flow_test(self, valve, *, m3=60.0, sec=900, ended=None, approve=True, **kwargs):
        """The technician measures 60 m3 in 15 minutes (240 m3/h); the agronomist approves it."""
        ended = ended or dt.datetime.now(UTC) - dt.timedelta(minutes=5)
        test = await self.record(
            "valve_flow_test",
            person="technician",
            valve_id=valve,
            measured_volume_m3=m3,
            duration_sec=sec,
            instrument="portable ultrasonic meter",
            tested_at=ended.isoformat(),
            **kwargs,
        )
        if not approve:
            return test
        return await self.record(
            "valve_flow_approval",
            record_id=test["record_id"],
            content_digest=test["content_digest"],
        )

    async def call(self, method, path, body=None, *, person="planner", expect=200, signed=True):
        import api.main as main
        import jwt

        # Two farms in one test: the caller's person, not that of the farm entered last.
        overrides = main.app.dependency_overrides
        self.mp.setitem(overrides, main.get_current_user, lambda: self.acting)
        self.platform.headers.pop("Authorization", None)
        if signed:
            now = dt.datetime.now(UTC)
            claims = {
                "sub": self.people[person].user_id,
                "tenant_id": self.tenant,
                "role": "owner",
                "iss": "sahool-platform",
                "aud": "sahool",
                "iat": int(now.timestamp()),
                "exp": int(now.timestamp()) + 600,
                "jti": uuid.uuid4().hex,
            }
            token = jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")
            self.platform.headers["Authorization"] = f"Bearer {token}"
        return await super().call(method, path, body, person=person, expect=expect)

    async def valve(self, field, *, valve=None, device=None, tenant=None):
        """A valve row and its actuator; the typed flow rate is there and must never be used."""
        tag = uuid.uuid4().hex[:8]
        valve, device = valve or f"v-{tag}", device or f"act-{tag}"
        tenant = tenant or self.tenant
        await self.admin.execute(
            "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id)"
            " VALUES ($1, $2::uuid, $1, 'actuator', $3) ON CONFLICT DO NOTHING",
            device,
            tenant,
            field,
        )
        await self.admin.execute(
            "INSERT INTO irrigation_valves (valve_id, tenant_id, name, field_id, device_id,"
            " flow_rate_lpm) VALUES ($1, $2::uuid, $1, $3, $4, 9999)",
            valve,
            tenant,
            field,
            device,
        )
        await self.stands_since(valve, dt.datetime.now(UTC) - dt.timedelta(days=365))
        return valve, device

    async def stands_since(self, valve, created, rebound=None):
        """An older valve row. The database allows it to a superuser alone, with triggers off."""
        async with self.admin.transaction():
            await self.admin.execute("SET LOCAL session_replication_role = replica")
            await self.admin.execute(
                "UPDATE irrigation_valves SET created_at = $2, binding_changed_at = $3"
                " WHERE valve_id = $1",
                valve,
                created,
                rebound,
            )

    async def metered_run(
        self,
        field,
        device,
        *,
        days_ago=RUN_DAYS_AGO,
        m3=120.0,
        minutes=30,
        meter=True,
        flow=None,
        plan_id=None,
    ):
        """Confirmed minutes of that valve, recorded by the real as-applied producer."""
        live = Live(self.mp)
        live.aa, live.rt, _runtime, _ledger = _platform()
        live.admin, live.tenant, live.field_id = self.admin, self.tenant, field
        live.actuator, live.season_id = device, f"s-{field}"
        live.meter = f"wm-{uuid.uuid4().hex[:8]}"
        await live.add_device(live.meter, "water_meter", self.tenant, field, device)
        start = _local_noon(days_ago)
        end = start + dt.timedelta(minutes=minutes)
        plan = live.plan(start=start, volume=100.0, plan_id=plan_id)
        opened = await live.command(plan, "open", start)
        closed = await live.command(plan, "close", end)
        if meter:
            two = dt.timedelta(minutes=2)
            await live.reading("water_meter_total", 1000.0, "m3", start - two)
            await live.reading("water_meter_total", 1000.0 + m3, "m3", end + two)
        if flow is not None:  # a flow sensor, not a meter: the volume is derived from time
            for minute in (5, 10, 20, 25):
                at = start + dt.timedelta(minutes=minute)
                await live.reading("water_flow_rate", flow, "m3/h", at)
        out = await live.produce(plan, opened, closed)
        # The chain was anchored after that run: its water is known, not inherited as unknown.
        await self.admin.execute(
            "UPDATE water_ledger SET decision = replace(decision, ';irrigation_unknown_inherited',"
            " '') WHERE field_id = $1",
            field,
        )
        return out

    async def ready_field(self, area_ha=0.12):
        """64 mm depleted, 80 % efficient. 0.12 ha is small enough for a single opening."""
        field = await self.watered_field()
        await self.admin.execute(
            "UPDATE fields SET area_ha = $2 WHERE field_id = $1", field, area_ha
        )
        return field

    def window(self, field, *, hours=20):
        now = dt.datetime.now(UTC)
        return {
            "season_id": f"s-{field}",
            "valid_from": now.isoformat(),
            "valid_until": (now + dt.timedelta(hours=hours)).isoformat(),
        }

    async def flow_evidence(self, field):
        from api.irrigation_state_guard import recorded_run_equipment
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self.people["planner"]) as conn:
            return (await recorded_run_equipment(conn, self.tenant, field))["flow_evidence"]

    async def refused(self, field, **changes):
        path = f"/api/v1/fields/{field}/irrigation-recommendation"
        body = {"submit_to_decision": True, "automatic_execution": self.window(field), **changes}
        return (await self.call("POST", path, body, expect=409))["detail"]

    async def plan_run(self, approved, *, expect=200, **changes):
        source = approved["value"][SOURCE]
        body = {
            "review_id": approved["review_id"],
            "candidate_lineage_id": approved["candidate_lineage_id"],
            "operation_type": "automatic_irrigation",
            "planned_start": source["valid_from"],
            "planned_end": source["valid_until"],
            "constraints": {k: v for k, v in source.items() if k not in BODIES},
            "required_resources": [{"device_id": source["actuator_device_id"]}],
            "idempotency_key": f"a-{uuid.uuid4().hex}",
            **changes,
        }
        path = f"/api/v1/decisions/{approved['decision_id']}/execution-plan"
        return await self.call("POST", path, body, expect=expect)

    async def __aexit__(self, *exc):
        async with self.admin.transaction():
            await self.admin.execute("SET LOCAL session_replication_role = replica")
            for table in (
                "irrigation_commissioning_tests_v2",
                "user_specialty_events",
                "irrigation_valves",
                "irrigation_water_ledger_reconciliations",
                "canonical_as_applied_irrigation_truths",
                "as_applied_irrigation_observations",
                "as_applied_irrigation_receipts",
                "as_applied_irrigation_runs",
                "device_telemetry",
                "device_commands_log",
                "iot_devices",
            ):
                await self.admin.execute(
                    f"DELETE FROM {table} WHERE tenant_id = $1::uuid",  # noqa: S608
                    self.tenant,
                )
        await super().__aexit__(*exc)


@pytest.fixture(autouse=True)
def flag(monkeypatch):
    monkeypatch.setenv(FLAG, "1")


# ── from the records to a plan ───────────────────────────────────────────────


async def test_the_sealed_run_is_approved_and_only_that_run_is_planned(
    monkeypatch,
    decision_service,  # noqa: F811
):
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        field = await farm.ready_field()
        await farm.root_policy()
        valve, device = await farm.valve(field)
        run = await farm.metered_run(field, device)
        assert run["volume_quality"] == "measured_meter", run
        approved = await farm.approved(field, automatic_execution=farm.window(field))
        source = approved["value"][SOURCE]
        # 51.2 mm net at 80 % is 64 gross; on 0.12 ha, 76.8 m3; at 120 m3 per half hour, 1152 s.
        assert (source["net_depth_mm"], source["target_depth_mm"]) == (51.2, 64.0)
        assert (source["target_volume_m3"], source["proven_flow_m3_h"]) == (76.8, 240.0)
        assert (source["opening_count"], source["opening_duration_sec"]) == (1, 1152)
        assert (source["soak_sec"], source["soak_evidence"]) == (None, None)
        assert (source["valve_id"], source["actuator_device_id"]) == (valve, device)
        assert source["flow_evidence"]["volume_m3"] == 120.0  # the meter, not the typed 9999
        assert "manual_execution_source" not in approved["value"]

        terms = {k: v for k, v in source.items() if k not in BODIES}
        end = dt.datetime.fromisoformat(source["valid_until"])
        earlier = (end - dt.timedelta(minutes=1)).isoformat()
        for changes, reason in (
            ({"constraints": {**terms, "opening_duration_sec": 1200}}, "plan_constraints_differ"),
            ({"constraints": {"max_irrigation_mm": 51.2}}, "source_incomplete"),
            ({"required_resources": [{"device_id": "another"}]}, "plan_valve_mismatch"),
            ({"target_zone_ids": ["z-1"]}, "zone_plan_refused"),
            ({"operation_type": "irrigation"}, "needs_automatic_irrigation_plan"),
            ({"planned_end": earlier}, "plan_window_differs"),
        ):
            answer = await farm.plan_run(approved, expect=409, **changes)
            assert reason in json.dumps(answer), (changes, answer)
        planned = await farm.plan_run(approved)
        assert planned["state"] == "planned"

        # Nothing opens the valve from it: no runner exists yet. Asked of the owner directly, so
        # that no earlier check of the platform answers in its place.
        plan_id = planned["execution_plan_id"]
        ids = {"decision_id": approved["decision_id"], "idempotency_key": uuid.uuid4().hex}
        authorized = await farm.call(
            "POST",
            f"/api/v1/execution-plans/{plan_id}/authorize-dispatch",
            {
                **ids,
                "review_id": approved["review_id"],
                "candidate_lineage_id": approved["candidate_lineage_id"],
                "policy_version": "p1",
                "weather_snapshot_id": "wx-1",
                "resource_snapshot_id": "res-1",
            },
        )
        for command, status in (("open_valve", 409), ("close", 200)):
            payload = {"device_id": device, "field_id": field, "duration_sec": 1152}
            async with httpx.AsyncClient(trust_env=False) as client:
                answer = await client.post(
                    f"{decision_service}/v1/dispatch-authorizations/"
                    f"{authorized['dispatch_authorization_id']}/execute",
                    json={
                        **ids,
                        "execution_plan_id": plan_id,
                        "dispatch_authorization_id": authorized["dispatch_authorization_id"],
                        "target_type": "equipment",
                        "target_id": device,
                        "operation_type": "automatic_irrigation",
                        "command_payload": {"command": command, "payload": payload},
                    },
                    headers={
                        "Authorization": f"Bearer {TOKEN}",
                        "X-Tenant-Id": farm.tenant,
                        "X-Requested-By": farm.people["planner"].user_id,
                    },
                )
            assert answer.status_code == status, (command, answer.text)
            assert ("automatic_run_has_no_runner" in answer.text) is (status == 409)


async def test_the_worked_example_with_the_soak_an_agronomist_recorded(
    monkeypatch,
    decision_service,  # noqa: F811
):
    """51.2 mm net, 64 gross, 2,560 m3, 22 openings."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        field = await farm.ready_field(area_ha=4)
        await farm.root_policy()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        assert await farm.refused(field) == "automatic_soak_missing"
        await farm.specialty("agronomist")
        await farm.record("field_soak", field_id=field, soak_sec=300, reason="clay loam, no runoff")
        approved = await farm.approved(field, automatic_execution=farm.window(field))
        source = approved["value"][SOURCE]
        assert (source["target_depth_mm"], source["target_volume_m3"]) == (64.0, 2560.0)
        assert (source["opening_count"], source["opening_duration_sec"]) == (22, 1745)
        assert source["planned_volume_m3"] < 2560.0
        assert (await farm.plan_run(approved))["state"] == "planned"
        # The same dose on 40 ha needs 107 h.
        await farm.admin.execute("UPDATE fields SET area_ha = 40 WHERE field_id = $1", field)
        assert await farm.refused(field) == "RUN_DOES_NOT_FIT_WINDOW"


# ── what is missing is named, and nothing is submitted ───────────────────────


async def test_each_missing_record_is_a_named_refusal(
    monkeypatch,
    decision_service,  # noqa: F811
):
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        from api.routers import irrigation_recommendation

        submitted = []

        async def record(payload, _tenant):
            submitted.append(payload)
            return {}

        monkeypatch.setattr(irrigation_recommendation, "_submit_candidate_to_decision", record)
        field = await farm.ready_field()
        await farm.root_policy()
        assert await farm.refused(field) == "automatic_valve_unknown"
        valve, device = await farm.valve(field)
        assert await farm.refused(field) == "automatic_valve_flow_unproven"
        # Flow x time without a meter is an estimate, not a proof.
        await farm.metered_run(field, device, meter=False, days_ago=7)
        assert await farm.refused(field) == "automatic_valve_flow_unproven"
        await farm.metered_run(field, device, days_ago=30)
        assert await farm.refused(field) == "automatic_valve_flow_evidence_stale"
        await farm.metered_run(field, device)

        async def field_record(column, value):
            sql = f"UPDATE fields SET {column} = $2 WHERE field_id = $1"  # noqa: S608
            await farm.admin.execute(sql, field, value)

        await field_record("area_ha", None)
        assert await farm.refused(field) == "automatic_field_area_unknown"
        await field_record("area_ha", 0.12)
        await field_record("irrigation_efficiency_pct", None)
        assert await farm.refused(field) == "automatic_application_efficiency_unknown"
        await field_record("irrigation_efficiency_pct", 0.8)
        assert await farm.refused(field) == "automatic_application_efficiency_implausible"
        await field_record("irrigation_efficiency_pct", 80)

        elsewhere = await farm.ready_field()
        await farm.valve(elsewhere, valve=f"{valve}-b", device=device)
        assert await farm.refused(field) == "automatic_actuator_moves_other_valves"
        await farm.admin.execute("DELETE FROM irrigation_valves WHERE valve_id=$1", f"{valve}-b")
        await farm.valve(field, valve=f"{valve}-c")
        assert await farm.refused(field) == "automatic_valve_not_single"
        await farm.admin.execute("DELETE FROM irrigation_valves WHERE valve_id=$1", f"{valve}-c")
        assert submitted == []
        # Newer runs that prove nothing about this valve do not hide the one that does.
        neighbour = f"{device}-n"
        await farm.admin.execute(
            "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id)"
            " VALUES ($1, $2::uuid, $1, 'actuator', $3)",
            neighbour,
            farm.tenant,
            field,
        )
        await farm.metered_run(field, neighbour, days_ago=4, m3=60.0)
        derived = await farm.metered_run(field, device, days_ago=3, meter=False, flow=90.0)
        assert derived["volume_quality"] == "derived_flow_time"
        # With every record back the same request is sealed: each refusal above was its own.
        await farm.advice(field, submit_to_decision=True, automatic_execution=farm.window(field))
        assert [p["decision_value"][SOURCE]["proven_flow_m3_h"] for p in submitted] == [240.0]
        monkeypatch.setenv(FLAG, "0")
        assert await farm.refused(field) == "automatic_irrigation_run_disabled"
        assert len(submitted) == 1


async def test_an_efficiency_below_the_farms_minimum_is_not_run_automatically(
    monkeypatch,
    decision_service,  # noqa: F811
):
    """ADR-0064: the field waters at 80 %. The advice says so and keeps its depth; no run is sealed."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        from api import irrigation_state_guard
        from api.routers import irrigation_recommendation

        submitted = []

        async def record(payload, _tenant):
            submitted.append(payload)
            return {}

        monkeypatch.setattr(irrigation_recommendation, "_submit_candidate_to_decision", record)
        field = await farm.ready_field()
        await farm.root_policy()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)

        async def method(name):
            for table in ("seasons", "fields"):
                sql = f"UPDATE {table} SET irrigation_type = $2 WHERE field_id = $1"  # noqa: S608
                await farm.admin.execute(sql, field, name if table == "seasons" else None)

        place = await farm_of(farm.admin, farm.tenant, field, farm.people["planner"].user_id)

        async def accept(name, percent):
            value = {"value": percent, "decided_by": "Dr A., report 12"} if percent else {}
            key = f"minimum_application_efficiency_pct.{name}"
            read = await farm.call("GET", f"/api/v1/settings?farm_id={place}")
            (version,) = [s["version"] for s in read["settings"] if s["key"] == key]
            body = {"scope": "farm", "key": key, "value": value}
            body |= {"farm_id": place, "expected_version": version}
            await farm.call("PUT", "/api/v1/settings", body)

        async def sealed():
            submitted.clear()
            await farm.advice(
                field, submit_to_decision=True, automatic_execution=farm.window(field)
            )
            return len(submitted) == 1

        async def told():
            advice = await farm.advice(field)
            said = advice["recommendation"]
            assert said["application"]["gross_refill_mm"] == 64.0, "the depth is never changed"
            notes = [n for n in advice["limitations"] if "farm" in n.partition(" ")[0]]
            return said["application"].get("farm_minimum_efficiency"), notes

        await method("drip")
        assert await sealed() and await told() == (None, []), "nobody set a minimum"
        await accept("drip", 85)
        assert await farm.refused(field) == ("automatic_application_efficiency_below_farm_minimum")
        minimum, (note,) = await told()
        assert minimum == 0.85 and note.startswith("application_efficiency_below_farm_minimum")
        await accept("drip", 80)
        assert await sealed() and await told() == (0.8, []), "exactly the minimum"
        await accept("drip", 85)
        await method("تقطير")
        assert await farm.refused(field) == ("automatic_application_efficiency_below_farm_minimum")
        await method("furrow")
        assert await sealed() and await told() == (None, []), "another method's minimum"
        for unknown in (None, "some new method"):
            await method(unknown)
            reason = "farm_efficiency_minimum_method_unknown"
            assert await farm.refused(field) == f"automatic_{reason}"
            _minimum, (note,) = await told()
            assert note.startswith(reason)

        async def minimum_of(name):
            await method(name)
            return await irrigation_state_guard.farm_efficiency_minimum(
                farm.admin, farm.tenant, field
            )

        assert await minimum_of("rainfed") is None, "no method of irrigation to compare"
        await accept("subsurface", 90)
        assert await minimum_of("subsurface") == {"minimum": 0.9, "method": "subsurface"}
        # One value that is no value stops its own method and those nobody can name.
        await farm.admin.execute(
            "UPDATE settings SET value = jsonb_set(value, '{value,value}', '900')"
            " WHERE tenant_id = $1::uuid AND key LIKE 'fs1:%.subsurface'",
            farm.tenant,
        )
        assert await minimum_of("subsurface") == {"problem": "farm_efficiency_minimum_unread"}
        assert await minimum_of("drip") == {"minimum": 0.85, "method": "drip"}
        assert "problem" in await minimum_of(None)

        await method("drip")
        await farm.admin.execute(
            "UPDATE settings SET value = jsonb_set(value, '{value}', '5')"
            " WHERE tenant_id = $1::uuid AND key LIKE 'fs1:%'",
            farm.tenant,
        )
        assert await farm.refused(field) == "automatic_farm_efficiency_minimum_unread"
        _minimum, (note,) = await told()
        assert note.startswith("farm_efficiency_minimum_unread")
        await accept("drip", None)
        assert await sealed() and await told() == (None, []), "unset again"

        async def unreadable(*_args, **_more):
            raise TimeoutError("database")

        with monkeypatch.context() as down:
            down.setattr("shared.agronomy.agronomic_settings.read_settings", unreadable)
            assert await farm.refused(field) == "automatic_farm_efficiency_minimum_unread"
        assert irrigation_state_guard.below_farm_minimum(0.1, None) is None
        await forget(farm.admin, farm.tenant)


async def test_a_valve_registered_after_the_run_is_not_the_valve_it_measured(monkeypatch):
    """The proof is of a valve, not of the actuator that moved another one before it."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        old, device = await farm.valve(field)
        await farm.metered_run(field, device)
        evidence = await farm.flow_evidence(field)
        assert (evidence["valve_id"], evidence["volume_m3"]) == (old, 120.0)
        await farm.admin.execute("DELETE FROM irrigation_valves WHERE valve_id = $1", old)
        new, _device = await farm.valve(field, device=device)
        await farm.stands_since(new, dt.datetime.now(UTC) - dt.timedelta(days=1))
        assert await farm.flow_evidence(field) is None
        await farm.stands_since(new, _local_noon(RUN_DAYS_AGO))  # as the run began
        assert await farm.flow_evidence(field) is None


async def test_only_a_verified_block_valve_run_of_this_field_is_a_proof(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm:
        field, elsewhere = await farm.ready_field(), await farm.ready_field()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        proof = await farm.flow_evidence(field)
        assert proof["volume_m3"] == 120.0
        run = "as_applied_irrigation_runs"
        truth = "canonical_as_applied_irrigation_truths"
        for table, column, wrong, right in (
            (truth, "status", "blocked", "verified"),
            (truth, "verification_status", "unverified", "verified"),
            (run, "application_profile", "swept_controller", "fixed_block_valve"),
            (run, "field_id", elsewhere, field),
            (run, "actuator_device_id", f"{device}-n", device),
        ):
            for value, expected in ((wrong, None), (right, proof)):
                async with farm.admin.transaction():
                    await farm.admin.execute("SET LOCAL session_replication_role = replica")
                    await farm.admin.execute(
                        f"UPDATE {table} SET {column} = $2 WHERE tenant_id = $1::uuid",  # noqa: S608
                        farm.tenant,
                        value,
                    )
                assert await farm.flow_evidence(field) == expected, (column, value)
        # A run too short to say anything does not hide the one that does.
        await farm.metered_run(field, device, days_ago=3, m3=0.5)
        assert await farm.flow_evidence(field) == proof


async def test_a_run_whose_length_is_unknown_shows_no_flow(monkeypatch):
    """Its meter is right and its time too long: 120 m3 in 30 minutes, the CLOSE confirmed after
    58, would read as half the flow, and the opening computed from it would last twice as long."""
    async with _AutoFarm(monkeypatch) as farm:
        from api.canonical_as_applied_irrigation import RUN_LENGTH_UNCERTAIN

        field = await farm.ready_field()
        _valve, device = await farm.valve(field)
        out = await farm.metered_run(field, device, days_ago=3, minutes=58)
        truth = out["reconciliation"]["truth"]
        assert truth["actual_volume_m3"] == 120.0 and truth["status"] == "verified"
        assert "CLOSE_AFTER_DEVICE_TIMER" in truth["limitations"]
        assert await farm.flow_evidence(field) is None
        await farm.metered_run(field, device)  # older, and its length is known
        proof = await farm.flow_evidence(field)
        assert (proof["volume_m3"], proof["runtime_minutes"]) == (120.0, 30.0)
        for reason in (*RUN_LENGTH_UNCERTAIN, None):
            written = await _rewrite_truth(
                farm, proof["run_id"], limitations=[reason or "OVERRUN_ABOVE_PLAN"]
            )
            expected = None if reason else {**proof, "as_applied_digest": written}
            assert await farm.flow_evidence(field) == expected, reason


async def _rewrite_truth(farm, run_id, **said) -> str:
    """Another truth of the same run, as the producer would have written it: digest included."""
    from api.canonical_as_applied_irrigation import fixed_block_truth_digest

    stored = await farm.admin.fetchval(
        "SELECT snapshot FROM canonical_as_applied_irrigation_truths WHERE run_id = $1::uuid",
        run_id,
    )
    snapshot = {**json.loads(stored), **said}
    snapshot["as_applied_digest"] = fixed_block_truth_digest(snapshot)
    await _alter(
        farm,
        "canonical_as_applied_irrigation_truths SET limitations = $2::jsonb, snapshot = $3::jsonb,"
        " as_applied_digest = $4 WHERE run_id = $1::uuid",
        run_id,
        json.dumps(snapshot["limitations"]),
        json.dumps(snapshot),
        snapshot["as_applied_digest"],
    )
    return snapshot["as_applied_digest"]


async def _alter(farm, change, *args) -> None:
    """One row changed by somebody the triggers of v334 do not stop."""
    async with farm.admin.transaction():
        await farm.admin.execute("SET LOCAL session_replication_role = replica")
        assert await farm.admin.execute(f"UPDATE {change}", *args) == "UPDATE 1"


_TRUTH_ROW = "canonical_as_applied_irrigation_truths SET {} WHERE run_id = $1::uuid"
_RUN_ROW = "as_applied_irrigation_runs SET {} WHERE id = $1::uuid"


@pytest.mark.parametrize(
    "change",
    [
        _TRUTH_ROW.format("actual_start_at = actual_start_at + interval '1 minute'"),
        _TRUTH_ROW.format("actual_end_at = actual_end_at + interval '20 days'"),
        _TRUTH_ROW.format("actual_runtime_minutes = 60"),
        _TRUTH_ROW.format("limitations = '[\"OVERRUN_ABOVE_PLAN\"]'"),
        _TRUTH_ROW.format("as_applied_digest = repeat('a', 64)"),
        _TRUTH_ROW.format("snapshot = snapshot || '{\"actual_volume_m3\": 60.0}'"),
        _TRUTH_ROW.format('snapshot = snapshot || \'{"status": "blocked"}\''),
        _TRUTH_ROW.format('snapshot = snapshot || \'{"verification_status": "unverified"}\''),
        # Rows no reader can make sense of are refused, not an internal error.
        _TRUTH_ROW.format("actual_end_at = 'infinity'"),
        _TRUTH_ROW.format('snapshot = snapshot || \'{"source_lineage": "a plan"}\''),
        _RUN_ROW.format("planned_start_at = planned_start_at - interval '1 minute'"),
        _RUN_ROW.format("plan_digest = repeat('0', 64)"),
        _RUN_ROW.format("controller_id = gen_random_uuid()"),
    ],
)
async def test_a_metered_run_that_was_changed_proves_no_flow(monkeypatch, caplog, change):
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        valve, device = await farm.valve(field)
        older = dt.datetime.now(UTC) - dt.timedelta(days=RUN_DAYS_AGO + 1)
        await farm.specialty("agronomist")
        await farm.flow_test(valve, ended=older)
        assert (await farm.flow_evidence(field))["kind"] == "commissioning_test"
        await farm.metered_run(field, device)
        proof = await farm.flow_evidence(field)
        assert proof["volume_m3"] == 120.0
        await _alter(farm, change, proof["run_id"])
        # The older commissioning test does not speak in its place.
        assert await farm.flow_evidence(field) is None
    said = f"metered_run_changed_after_it_was_recorded run_id={proof['run_id']}"
    assert said in caplog.text


async def test_a_refused_run_whose_status_was_rewritten_proves_no_flow(monkeypatch):
    """The digest holds why the producer refused it, not the status that follows from it."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        _valve, device = await farm.valve(field)
        run = (await farm.metered_run(field, device))["producer"]["run_id"]
        assert (await farm.flow_evidence(field))["run_id"] == run
        await _rewrite_truth(farm, run, blocking_reasons=["METER_SHARED_WITH_OVERLAPPING_VALVE"])
        assert await farm.flow_evidence(field) is None


async def test_another_valves_metered_run_cannot_be_moved_to_this_one(monkeypatch):
    """Its actuator, or its field, was rewritten in the row; both are in what was signed."""
    async with _AutoFarm(monkeypatch) as farm:
        old, field = await farm.ready_field(), await farm.ready_field()
        _valve, theirs = await farm.valve(old)
        _valve, device = await farm.valve(field)
        run = (await farm.metered_run(old, theirs))["producer"]["run_id"]
        assert await farm.flow_evidence(field) is None
        for change, value in (("actuator_device_id = $2", device), ("field_id = $2", field)):
            await _alter(farm, _RUN_ROW.format(change), run, value)
        assert await farm.flow_evidence(field) is None


async def test_a_replaced_valve_does_not_inherit_the_run_of_the_one_before_it(monkeypatch):
    """The same field and plan; only the run's actuator was rewritten to the new valve's."""
    async with _AutoFarm(monkeypatch) as farm:
        field = await farm.ready_field()
        old = f"old-{uuid.uuid4().hex[:8]}"
        _valve, device = await farm.valve(field)
        run = (await farm.metered_run(field, old))["producer"]["run_id"]
        assert await farm.flow_evidence(field) is None
        await _alter(farm, _RUN_ROW.format("actuator_device_id = $2"), run, device)
        assert await farm.flow_evidence(field) is None


async def test_a_rewritten_plan_with_its_own_digest_is_not_the_one_that_was_measured(monkeypatch):
    """The run agrees with itself again; the truth was measured against another plan."""
    async with _AutoFarm(monkeypatch) as farm:
        from api.irrigation_closed_loop_runtime import _plan_from_row

        field = await farm.ready_field()
        _valve, device = await farm.valve(field)
        run = (await farm.metered_run(field, device))["producer"]["run_id"]
        assert (await farm.flow_evidence(field))["run_id"] == run
        row = dict(
            await farm.admin.fetchrow(
                "SELECT * FROM as_applied_irrigation_runs WHERE id = $1::uuid", run
            )
        )
        start = row["planned_start_at"] - dt.timedelta(minutes=5)
        digest = _plan_from_row({**row, "planned_start_at": start}).plan_digest
        change = _RUN_ROW.format("planned_start_at = $2, plan_digest = $3")
        await _alter(farm, change, run, start, digest)
        assert await farm.flow_evidence(field) is None


@pytest.mark.parametrize("role", ["app", "owner of the tables"])
async def test_what_was_measured_cannot_be_changed_or_removed(monkeypatch, role):
    """v334: the application's own role had UPDATE and DELETE on all four tables."""
    import asyncpg

    tables = (
        "as_applied_irrigation_runs",
        "as_applied_irrigation_receipts",
        "as_applied_irrigation_observations",
        "canonical_as_applied_irrigation_truths",
    )
    async with _AutoFarm(monkeypatch) as farm:
        from api.platform_runtime import tenant_connection

        field = await farm.ready_field()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)

        async def refused(conn):
            for table in tables:
                kept = f"SELECT array_agg(t ORDER BY id) FROM {table} t WHERE tenant_id = $1::uuid"
                before = await conn.fetchval(kept, farm.tenant)
                assert before, table
                for change in (
                    f"UPDATE {table} SET created_at = created_at WHERE tenant_id = '{farm.tenant}'",
                    f"DELETE FROM {table} WHERE tenant_id = '{farm.tenant}'",
                    *([f"TRUNCATE {table} CASCADE"] if conn is farm.admin else []),
                ):
                    with pytest.raises(asyncpg.PostgresError, match="is append-only") as told:
                        async with conn.transaction():
                            await conn.execute(change)
                    assert told.value.sqlstate == "55000", change
                assert await conn.fetchval(kept, farm.tenant) == before

        if role == "app":
            async with tenant_connection(farm.people["planner"]) as conn:
                await refused(conn)
        else:
            await refused(farm.admin)


async def test_another_tenants_valve_and_metered_run_prove_nothing(monkeypatch):
    async with _AutoFarm(monkeypatch) as farm, _AutoFarm(monkeypatch) as other:
        from api.irrigation_state_guard import recorded_run_equipment
        from api.platform_runtime import tenant_connection

        field = await farm.ready_field()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        async with tenant_connection(farm.people["planner"]) as conn:
            own = await recorded_run_equipment(conn, farm.tenant, field)
        assert own["flow_evidence"]["actuator_device_id"] == device
        assert len(own["valves"]) == 1
        # Another tenant, even one that names this field and this tenant, reads nothing.
        async with tenant_connection(other.people["planner"]) as conn:
            for named in (other.tenant, farm.tenant):
                seen = await recorded_run_equipment(conn, named, field)
                assert seen == {
                    "application_efficiency": None,
                    "irrigated_area_ha": None,
                    "valves": [],
                    "flow_evidence": None,
                    "soak_evidence": None,
                }


# ── who may approve ──────────────────────────────────────────────────────────


async def test_only_a_signed_person_other_than_the_creator_approves(
    monkeypatch,
    decision_service,  # noqa: F811
):
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        # UserSchema has no such field today. The creator is the user id all the same: under a display
        # name the creator would pass for another person below.
        farm.people["planner"].username = "farm-manager"
        field = await farm.ready_field()
        await farm.root_policy()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        advice = await farm.advice(
            field, submit_to_decision=True, automatic_execution=farm.window(field)
        )
        queue = await farm.call("GET", "/api/v1/decisions/review-queue", person="reviewer")
        item = next(i for i in queue["items"] if i["decision_id"] == advice["decision_id"])
        value = json.loads(item["decision_value"])

        def review(tag):
            return {
                "action": "approve",
                "reason": "seen",
                "candidate_lineage_id": value["candidate_lineage_id"],
                "decision_value_digest": item["decision_value_digest"],
                "expected_state": "pending_approval",
                "idempotency_key": f"{tag}-{advice['decision_id']}",
                "policy_version": "p1",
            }

        path = f"/api/v1/decisions/{advice['decision_id']}/review"
        own = await farm.call("POST", path, review("own"), person="planner", expect=403)
        assert "automatic_run_needs_another_approver" in json.dumps(own)
        # No signature, only a name in a header: how the policy bridge approves.
        unsigned = await farm.call(
            "POST", path, review("hdr"), person="reviewer", expect=403, signed=False
        )
        assert "automatic_run_needs_a_signed_person" in json.dumps(unsigned)
        done = await farm.call("POST", path, review("ok"), person="reviewer")
        assert done["review_id"]


async def test_a_manual_sources_water_digest_holds_after_the_database_gave_it_back():
    """jsonb gives -0.0 back as 0.0. Sealed as it came, such a decision could be approved and never
    planned: the digest of the stored water would no longer be the one that was signed."""
    from api.irrigation_engineering_workspace import (
        ManualIrrigationIntent,
        build_manual_source,
        digest,
    )

    now = dt.datetime.now(UTC)
    scope = {"tenant_id": str(uuid.uuid4()), "field_id": "fld_1", "season_id": "s-1"}
    until = (now + dt.timedelta(days=1)).isoformat()
    rain = {"rain_recent_mm": -0.0}
    source = build_manual_source(
        intent=ManualIrrigationIntent(
            season_id="s-1",
            system_id="pivot-1",
            irrigated_area_ha=4.0,
            application_efficiency=0.8,
            source_reference="Reviewed farm survey reference 17",
            observed_at=now - dt.timedelta(days=1),
            valid_from=now,
            valid_until=now + dt.timedelta(hours=1),
        ),
        **scope,
        canonical={**scope, "operational_eligible": True, "valid_until": until},
        applied_status="recorded",
        recommendation={"should_irrigate": True, "target_refill_mm": 10},
        weather=rain,
        et0={"et0_mm": 5.0},
    )
    conn = await asyncpg.connect(APP_DSN)
    try:
        await conn.execute("CREATE TEMP TABLE kept (name TEXT PRIMARY KEY, body JSONB NOT NULL)")

        async def given_back(name, body):
            await conn.execute("INSERT INTO kept VALUES ($1, $2)", name, json.dumps(body))
            return json.loads(await conn.fetchval("SELECT body FROM kept WHERE name = $1", name))

        # The fact itself: the sign is lost, and a digest taken before it with it.
        raw = await given_back("raw", rain)
        assert math.copysign(1, rain["rain_recent_mm"]) == -1
        assert (raw, math.copysign(1, raw["rain_recent_mm"])) == ({"rain_recent_mm": 0.0}, 1)
        assert digest(raw) != digest(rain)

        water = await given_back("water", source["water_truth"])
    finally:
        await conn.close()
    assert water["weather"] == {"rain_recent_mm": 0.0}
    assert digest(water) == source["water_truth_digest"]


async def test_the_owner_refuses_a_run_that_was_not_sealed_by_these_rules(
    monkeypatch,
    decision_service,  # noqa: F811
):
    """Straight to decision-service, past the platform: it trusts its own arithmetic only."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        from api.routers import irrigation_recommendation

        kept = []

        async def record(payload, _tenant):
            kept.append(payload)
            return {}

        monkeypatch.setattr(irrigation_recommendation, "_submit_candidate_to_decision", record)
        field = await farm.ready_field()
        await farm.root_policy()
        _valve, device = await farm.valve(field)
        await farm.metered_run(field, device)
        await farm.advice(field, submit_to_decision=True, automatic_execution=farm.window(field))
        sealed = json.loads(json.dumps(kept[0], default=str))
        headers = {"Authorization": f"Bearer {TOKEN}", "X-Tenant-Id": farm.tenant}

        async def store(expect, reason=None, **changes):
            body = {**sealed, "decision_id": f"dec_{uuid.uuid4().hex}", **changes}
            async with httpx.AsyncClient(trust_env=False) as client:
                answer = await client.post(
                    f"{decision_service}/v1/decisions/record",
                    # ASCII, so that a lone surrogate travels as the escape a client can send.
                    content=json.dumps(body, default=str),
                    headers={**headers, "Content-Type": "application/json"},
                )
            assert answer.status_code == expect, answer.text[:400]
            assert reason is None or answer.json()["detail"] == reason

        doctored = json.loads(json.dumps(sealed["decision_value"]))
        doctored[SOURCE]["opening_duration_sec"] = 1500
        mismatch = "automatic_irrigation_source_amount_mismatch"
        await store(422, mismatch, decision_value=doctored)

        def changed(where, key, value):
            copy = json.loads(json.dumps(sealed["decision_value"]))
            node = copy
            for step in where:
                node = node[step]
            node[key] = value
            return copy

        rain = (SOURCE, "water_truth", "weather")
        for value, reason in (
            (changed((SOURCE,), "max_irrigation_mm", 640.0), "source_unknown_key"),
            (changed(rain, "max_irrigation_mm", 640.0), "source_unknown_key"),
            (changed(rain, "rain_recent_mm", -0.0), "source_number_unstable"),
            (
                changed((SOURCE, "flow_evidence"), "run_id", "\ud800"),
                "source_evidence_digest_mismatch",
            ),
            (changed((), "note", "\ud800"), "decision_unstorable"),
            (changed((), "note", "\x00"), "decision_unstorable"),
        ):
            await store(422, f"automatic_irrigation_{reason}", decision_value=value)
        beside = changed((), "constraints", {"max_irrigation_mm": 640.0})
        await store(422, "automatic_run_has_another_limit", decision_value=beside)
        for where, key in (((), "recommendation"), (("recommendation",), "application")):
            await store(422, decision_value=changed(where, key, "text"))
        await store(
            422, "automatic_run_requires_irrigation_decision", decision_type="irrigation_deficit"
        )
        headers["X-Tenant-Id"] = str(uuid.uuid4())
        await store(422, "automatic_irrigation_source_scope_mismatch")
        headers["X-Tenant-Id"] = farm.tenant
        await store(200)


async def test_signed_run_reserves_the_approved_volume_then_releases_on_no_runner(
    monkeypatch, decision_service, manual_live
):
    """Use both real owners. A signed plan alone is never permission to move equipment."""
    from decimal import Decimal

    from api.decision_service_client import get_execution_plan_state
    from test_manual_irrigation_reservation_live_pg import _balance, _budget

    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "true")
    ctx = manual_live
    farm = _AutoFarm(monkeypatch, decision_service)
    farm.tenant = str(ctx["tenant"])
    async with farm:
        field = await farm.ready_field()
        await farm.root_policy()
        valve, device = await farm.valve(field)
        await farm.specialty("agronomist")
        await farm.specialty("technician")
        await farm.flow_test(valve)
        approved = await farm.approved(field, automatic_execution=farm.window(field))
        source = approved["value"][SOURCE]
        plan_id = (await farm.plan_run(approved))["execution_plan_id"]
        ids = {"decision_id": approved["decision_id"], "idempotency_key": uuid.uuid4().hex}
        authorized = await farm.call(
            "POST",
            f"/api/v1/execution-plans/{plan_id}/authorize-dispatch",
            {
                **ids,
                "review_id": approved["review_id"],
                "candidate_lineage_id": approved["candidate_lineage_id"],
                "policy_version": "p1",
                "weather_snapshot_id": "wx-1",
                "resource_snapshot_id": "res-1",
            },
        )
        auth = authorized["dispatch_authorization_id"]
        # Connect the field to the existing test well with its governed target and budget.
        await farm.admin.execute(
            "INSERT INTO field_irrigation_source_assignments "
            "(tenant_id,field_id,water_source_id,valid_from) VALUES ($1,$2,$3,now()-interval '1 hour')",
            ctx["tenant"],
            field,
            ctx["source"],
        )
        await farm.admin.execute(
            "INSERT INTO irrigation_target_bindings (tenant_id,project_id,terminal_node_id,"
            " target_type,target_id,target_version_id,valid_from)"
            " VALUES ($1,$2,$3,'field',$4,'tv1',now()-interval '1 hour')",
            ctx["tenant"],
            ctx["project"],
            ctx["nv"],
            field,
        )
        await _budget(ctx, "1000")
        state = await get_execution_plan_state(plan_id, tenant_id=farm.tenant)
        assert state["bound"] is True
        assert state["constraints"]["planned_volume_m3"] == source["planned_volume_m3"]
        wire = {
            "execution_plan_id": plan_id,
            "device_id": device,
            "field_id": field,
            "duration_sec": source["opening_duration_sec"],
        }
        response = await farm.call(
            "POST",
            f"/api/v1/dispatch-authorizations/{auth}/execute",
            {
                **ids,
                "dispatch_authorization_id": auth,
                "execution_plan_id": plan_id,
                "target_type": "equipment",
                "target_id": device,
                "operation_type": "automatic_irrigation",
                "command_payload": {"command": "open_valve", "payload": wire},
            },
            expect=409,
        )
        assert "automatic_run_has_no_runner" in json.dumps(response), response
        rows = await farm.admin.fetch(
            "SELECT state,reserved_flow_m3h * extract(epoch FROM"
            " upper(active_interval) - lower(active_interval))/3600 AS volume"
            " FROM irrigation_resource_reservations WHERE tenant_id=$1 AND execution_ref_id=$2"
            " AND execution_ref_type='execution_request'",
            ctx["tenant"],
            auth,
        )
        assert [row["state"] for row in rows] == ["cancelled", "cancelled"]
        assert all(Decimal("76.8") <= row["volume"] < Decimal("76.9") for row in rows)
        assert await _balance(ctx) == (0, 0, 1000)
        assert (await get_execution_plan_state(plan_id, tenant_id=farm.tenant))[
            "execution_request"
        ] is None


async def test_a_manual_window_longer_than_its_water_evidence_is_refused_by_name(
    monkeypatch,
    decision_service,  # noqa: F811
):
    """With the runs switched on too: the refusal of the manual specification is not a crash."""
    async with _AutoFarm(monkeypatch, decision_service) as farm:
        await farm.root_policy()
        field = await farm.ready_field(area_ha=4)
        said = farm.declared(field, 0.8)
        said["valid_until"] = (dt.datetime.now(dt.UTC) + dt.timedelta(days=30)).isoformat()
        path = f"/api/v1/fields/{field}/irrigation-recommendation"
        body = {"submit_to_decision": True, "manual_execution": said}
        answer = await farm.call("POST", path, body, expect=409)
        assert answer == {"detail": "manual_window_exceeds_water_evidence_validity"}
