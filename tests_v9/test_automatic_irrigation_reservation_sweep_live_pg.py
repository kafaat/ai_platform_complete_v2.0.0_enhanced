"""ADR-0058 — a well's water from the execute route to the scheduler's settlement, live PostgreSQL.

The chain of ``test_automatic_settlement_sweep_live_pg.py`` (a real decision-service process, the
actuator's dispatch and ack code, the platform's own sweep) on the well field of
``test_manual_irrigation_reservation_live_pg.py``, with one difference: the authorization is
executed through the platform's route, which reserves the water first. Nothing here calls the
reservation, the producer or the settlement. Budgets are synthetic and no valve is moved.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import os
import uuid
from decimal import Decimal
from types import SimpleNamespace

import asyncpg
import pytest
from fastapi import HTTPException
from test_aquifer_budget_live_pg import _scope
from test_manual_irrigation_reservation_live_pg import (
    _balance,
    _budget,
    manual_live,  # noqa: F401 — the fixture this module builds on
)

from shared import automatic_irrigation_run as automatic_run
from tests_v9.test_automatic_settlement_sweep_live_pg import (
    _ADMIN_DSN,
    _APP_DSN,
    MIN,
    World,
    _ago,
    _farm_record,
    _one,
    _person_posts,
    _today,
    decision_service,  # noqa: F401 — the fixture this module builds on
)

# A shared run without the two databases skips here; a certified run may not.
if not (_ADMIN_DSN and _APP_DSN) and os.getenv("AQUIFER_BUDGET_CERTIFICATION_REQUIRED") == "1":
    raise RuntimeError("AQUIFER_BUDGET_CERTIFICATION_REQUIRED=1 without a database")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    ),
]


class WellWorld(World):
    """The dispatched world of ADR-0049 whose field draws on the governed well."""

    def __init__(self, monkeypatch, service, ctx):
        super().__init__(monkeypatch, service)
        self.ctx, self.tenant, self.field_id = ctx, str(ctx["tenant"]), ctx["f1"]
        self.answers: dict[str, dict] = {}

    async def _post(self, path, body, tenant, **headers):
        if not path.endswith("/execute"):
            return await super()._post(path, body, tenant, **headers)
        from api.routers import decision_review as route

        authorization = body["dispatch_authorization_id"]
        answer = await route.create_authorized_execution_request(
            authorization, route.ExecutionRequest(**body), user=self._user(tenant)
        )
        self.answers[authorization] = answer
        return answer

    async def reservations(self, req) -> list[dict]:
        await _scope(self.admin, self.ctx["tenant"])
        rows = await self.admin.fetch(
            "SELECT state, aquifer_settled_proven_m3 FROM irrigation_resource_reservations"
            " WHERE tenant_id = $1 AND execution_ref_type = 'execution_request'"
            " AND execution_ref_id = $2",
            self.ctx["tenant"],
            req["authorization_id"],
        )
        return [dict(row) for row in rows]

    async def key_of(self, authorization) -> str:
        conn = await asyncpg.connect(self.decision_dsn)
        try:
            return await conn.fetchval(
                "SELECT idempotency_key FROM decision_execution_requests"
                " WHERE dispatch_authorization_id = $1",
                authorization,
            )
        finally:
            await conn.close()

    async def states(self, req) -> list[str]:
        return sorted(row["state"] for row in await self.reservations(req))

    async def flagged(self, req) -> list[dict]:
        rows = await self.admin.fetch(
            "SELECT e.payload FROM irrigation_resource_reservation_events e"
            " JOIN irrigation_resource_reservations r USING (tenant_id, reservation_id)"
            " WHERE r.execution_ref_id = $1 AND e.payload ? 'flags' ORDER BY e.occurred_at",
            req["authorization_id"],
        )
        return [json.loads(row["payload"]) for row in rows]

    async def flow(self, opened, m3h=30.0, minutes=20):
        for step in range(minutes + 1):
            await self.reading("water_flow_rate", m3h, "m3/h", opened + step * MIN)


@pytest.fixture
async def well(monkeypatch, decision_service, manual_live):  # noqa: F811
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "true")
    async with WellWorld(monkeypatch, decision_service, manual_live) as live:
        yield live


async def test_a_dispatched_run_reserves_settles_and_returns_the_rest_by_itself(well):
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    run, close = await well.irrigate(opened)  # 5 mm over 2 ha: 100 m3
    held = well.answers[run["authorization_id"]]["water_reservation"]
    assert Decimal("100") <= Decimal(held["reserved_m3"]) < Decimal("100.1")
    assert "water_reservation" not in well.answers[close["authorization_id"]]
    assert await well.states(run) == ["reserved", "reserved"]
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 80.0)

    await well.tick()

    assert [b["m3"] for b in await well.booked(run)] == [80.0]
    assert await well.states(run) == ["released", "released"]
    assert await _balance(well.ctx) == (80, 0, 920)
    await well.tick()
    assert await well.sweep() == [], "a settled run is asked again without new evidence"
    assert await _balance(well.ctx) == (80, 0, 920)


async def test_booking_and_settlement_are_one_transaction(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run, _ = await well.irrigate(_ago(60))
    await well.metered(_ago(62), _ago(38), 80.0)
    real = well.rt._settlement_outcome

    def dies(command, result, *, waiting):
        assert result["water_reservation"]["status"] == "settled"
        raise ConnectionResetError("the worker was killed before commit")

    monkeypatch.setattr(well.rt, "_settlement_outcome", dies)
    item = _one(await well.sweep(), run)
    assert item["reasons"] == ["SETTLEMENT_ERROR:ConnectionResetError"]
    assert await well.booked(run) == [] and await well.states(run) == ["reserved", "reserved"]
    assert (await _balance(well.ctx))[0] == 0
    monkeypatch.setattr(well.rt, "_settlement_outcome", real)
    results = await asyncio.gather(*(well.sweep() for _ in range(3)))
    assert any(_one(r, run)["outcome"] == "settled" for r in results if r)
    assert len(await well.booked(run)) == 1
    assert await _balance(well.ctx) == (80, 0, 920)


async def test_a_better_reading_after_settlement_is_refused_by_name_and_kept(well):
    """v298 writes a settlement once: no correction, no top-up, and nothing is hidden."""
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    await well.flow(opened)  # 30 m3/h over 20 minutes: 10 m3
    first = _one(await well.sweep(), run)
    settled = Decimal(first["water_reservation"]["proven_m3"])
    assert first["volume_quality"] == "derived_flow_time" and 9 < settled < 11

    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 120.0)  # above the 100 reserved
    late = _one(await well.sweep(), run)["water_reservation"]
    assert late["status"] == "replayed"
    correction = late["correction"]
    assert (correction["status"], correction["reason"]) == (
        "refused",
        "AQUIFER_SETTLEMENT_WRITTEN_ONCE",
    )
    assert (correction["later_m3"], correction["later_quality"]) == ("120.0", "measured_meter")
    assert Decimal(correction["difference_m3"]) == 120 - settled
    assert late["flags"] == [
        "AQUIFER_SETTLEMENT_CORRECTION_REFUSED",
        "AUTOMATIC_USE_EXCEEDED_RESERVATION",
    ]
    await well.sweep()
    assert len(await well.booked(run)) == 1
    # The budget row cannot take the difference, so it is counted beside it.
    used, _, left = await _balance(well.ctx)
    assert used == settled and abs(left - 880) < Decimal("0.001")
    (event,) = await well.flagged(run)
    assert (event["settlement"], event["measured_m3"]) == ("correction_refused", "120.0")


async def test_a_run_whose_approval_was_withdrawn_is_settled_and_stays_flagged(well):
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    conn = await asyncpg.connect(well.decision_dsn)
    try:  # the owner offers no withdrawal after dispatch: write what its row would then say
        async with conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            await conn.execute(
                "UPDATE decision_record SET review_state = 'rejected' WHERE decision_id = $1",
                run["decision_id"],
            )
    finally:
        await conn.close()
    first = _one(await well.sweep(), run)["water_reservation"]
    assert first["status"] == "provisional_unconfirmed"
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 80.0)
    water = _one(await well.sweep(), run)["water_reservation"]
    assert water["status"] == "settled"
    assert first["flags"] == water["flags"] == ["AQUIFER_USE_APPROVAL_NOT_STANDING"]
    assert await _balance(well.ctx) == (80, 0, 920)


async def test_a_withdrawn_run_is_noted_in_the_lock_order_of_every_sweep(well):
    """Run first, reservation second: another sweep holds the run when this one arrives."""
    from api.irrigation_automatic_reservation import _lock_authorization

    await _budget(well.ctx, "1000")
    run, _ = await well.irrigate(_ago(60))
    await well.sweep()
    command = await well.admin.fetchrow(
        "SELECT command_id, device_id, device_acked_at, payload ->> 'field_id' AS field_id,"
        " payload ->> 'execution_plan_id' AS execution_plan_id FROM device_commands_log"
        " WHERE command_id = $1",
        run["command_id"],
    )
    run_id = await well.admin.fetchval(
        "SELECT id::text FROM as_applied_irrigation_runs WHERE execution_plan_id = $1",
        command["execution_plan_id"],
    )
    state = await well.rt._read_plan_state(command["execution_plan_id"], tenant_id=well.tenant)
    sweep = None
    async with well.admin.transaction():
        await well.admin.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", f"irrigation-run:{run_id}"
        )
        sweep = asyncio.create_task(
            well.rt.settle_dispatched_command(
                well._user(),
                {**command, "run_id": None},
                state={**state, "bound": False},
                now=_ago(0),
            )
        )
        await asyncio.sleep(0.7)
        assert not sweep.done()
        await _lock_authorization(well.admin, well.tenant, run["authorization_id"])
    water = (await asyncio.wait_for(sweep, 20))["water_reservation"]
    assert water["flags"] == ["AQUIFER_USE_APPROVAL_NOT_STANDING"]


async def test_with_the_flag_off_settlement_does_not_need_the_reservations_table(well, monkeypatch):
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "false")
    run, _ = await well.irrigate(_ago(60))
    await well.metered(_ago(62), _ago(38), 80.0)
    role = await well.ctx["app"].fetchval("SELECT current_user")
    table = "irrigation_resource_reservations"
    await well.admin.execute(f'REVOKE SELECT ON {table} FROM "{role}"')
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await well.ctx["app"].fetch(f"SELECT 1 FROM {table}")
        item = _one(await well.sweep(), run)
    finally:
        await well.admin.execute(f'GRANT SELECT ON {table} TO "{role}"')
    assert item["outcome"] == "settled" and "water_reservation" not in item
    assert [b["m3"] for b in await well.booked(run)] == [80.0]


async def test_a_meter_read_after_an_unreserved_run_was_booked_counts_above_it(well, monkeypatch):
    flag = "AUTOMATIC_IRRIGATION_RESERVATION_ENABLED"
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    monkeypatch.setenv(flag, "false")
    run, _ = await well.irrigate(opened)
    monkeypatch.setenv(flag, "true")
    await well.flow(opened)
    await well.sweep()
    assert 989 < (await _balance(well.ctx))[2] < 991  # 10 m3 from flow and time
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 120.0)
    await well.sweep()
    assert [b["m3"] < 11 for b in await well.booked(run)] == [True]  # written once
    assert (await _balance(well.ctx))[2] == 880


async def test_a_first_measurement_after_a_provisional_pass_settles_it(well):
    await _budget(well.ctx, "1000")
    run, _ = await well.irrigate(_ago(60))
    first = _one(await well.sweep(), run)
    assert first["outcome"] == "unsettled"
    assert first["water_reservation"]["status"] == "provisional_unconfirmed"
    assert await well.states(run) == ["active", "active"]
    # Its window over, it is still one entry: a run accounted for is not listed as an opening too.
    late = await well.sweep(now=_ago(-24 * 60))
    assert _one(late, run)["outcome"] == "unsettled"
    await well.metered(_ago(62), _ago(38), 77.0)
    assert _one(await well.sweep(), run)["water_reservation"]["status"] == "settled"
    assert (await _balance(well.ctx))[:2] == (77, 0)


async def test_a_run_the_sweep_cannot_record_keeps_its_water_and_says_so(well, caplog):
    await _budget(well.ctx, "150")
    run, _ = await well.irrigate(_ago(60), season=None)
    await well.metered(_ago(62), _ago(38), 77.0)
    for _ in range(2):
        item = _one(await well.sweep(), run)
        assert item["reasons"] == ["DECISION_SEASON_UNKNOWN"]
        assert item["water_reservation"]["status"] == "held_run_not_recorded"
        assert item["water_reservation"]["reservation_held"] is True
    assert await well.states(run) == ["reserved", "reserved"]
    assert (await _balance(well.ctx))[1] >= 100
    with pytest.raises(HTTPException) as err:  # the held water is not lent to the next run
        await well.request("open")
    assert err.value.status_code == 409
    with caplog.at_level("WARNING"):
        await well.tick()
    assert any("held_run_not_recorded" in r.getMessage() for r in caplog.records)


async def test_use_above_the_share_settles_by_itself_once_the_share_allows_it(well):
    await _budget(well.ctx, "110")
    run, _ = await well.irrigate(_ago(60))
    await well.metered(_ago(62), _ago(38), 130.0)
    for _ in range(2):
        water = _one(await well.sweep(), run)["water_reservation"]
        assert water["status"] == "pending_share_exceeded" and water["measured_m3"] == "130.0"
    assert [b["m3"] for b in await well.booked(run)] == [130.0]  # the field's own ledger has it
    await well.admin.execute(
        "UPDATE irrigation_water_allocations SET daily_allocation_m3 = 200, budget_version = 'v2'"
        " WHERE tenant_id = $1",
        well.ctx["tenant"],
    )
    assert _one(await well.sweep(), run)["water_reservation"]["status"] == "settled"
    assert await _balance(well.ctx) == (130, 0, 70)
    assert await well.sweep() == []


async def test_the_sweep_returns_the_water_of_a_command_that_never_ran(well, monkeypatch):
    await _budget(well.ctx, "1000")
    monkeypatch.setattr(well.actuator_mod, "ACTUATOR_MODE", "simulation")
    run = await well.request("open")
    assert await well.dispatch() == 1
    assert await well.states(run) == ["reserved", "reserved"]
    assert await well.sweep() == []
    assert await well.states(run) == ["cancelled", "cancelled"]
    assert (await _balance(well.ctx))[:2] == (0, 0)


async def test_the_real_owner_refuses_and_the_water_returns(well):
    """The definite refusal as decision-service words it, not as a fake does."""
    await _budget(well.ctx, "1000")
    with pytest.raises(HTTPException) as err:
        await well.request("open", duration=999_999)
    assert 400 <= err.value.status_code < 500, err.value.detail
    rows = await well.admin.fetch(
        "SELECT state FROM irrigation_resource_reservations WHERE tenant_id = $1",
        well.ctx["tenant"],
    )
    assert [row["state"] for row in rows] == ["cancelled", "cancelled"]


async def _again(well, req, duration=1800):
    """The same execute body once more, as a caller whose first answer was lost sends it."""
    from api.routers import decision_review as route

    authorization = req["authorization_id"]
    body = {
        "dispatch_authorization_id": authorization,
        "execution_plan_id": req["plan_id"],
        "decision_id": req["decision_id"],
        "target_type": "equipment",
        "target_id": req["device"],
        "operation_type": "irrigation",
        "command_payload": {
            "device_id": req["device"],
            "command": "open",
            "field_id": well.field_id,
            "payload": {"execution_plan_id": req["plan_id"], "duration_sec": duration},
        },
        "idempotency_key": await well.key_of(authorization),
    }
    return await route.create_authorized_execution_request(
        authorization, route.ExecutionRequest(**body), user=well._user()
    )


@pytest.mark.parametrize("flag", ["true", "false"])
async def test_an_execute_replayed_after_dispatch_is_the_same_one_command(well, monkeypatch, flag):
    """The real owner, before and after the actuator took the request, and after the run settled."""
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", flag)
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    run = await well.request("open", start=opened)
    before = await _again(well, run)
    assert (before["state"], before["replay"]) == ("queued", True)
    assert await well.dispatch() == 1
    held = ["reserved", "reserved"] if flag == "true" else []
    for _ in range(2):
        after = await _again(well, run)
        assert (after["state"], after["replay"]) == ("accepted", True)
        assert after["execution_request_id"] == run["command_id"]
        assert await well.states(run) == held
    assert await well.dispatch() == 0
    await well.device_ack(run, opened)
    await well.act("close", opened + 20 * MIN)
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 80.0)
    await well.sweep()
    assert (await _again(well, run))["state"] == "accepted"
    assert await well.dispatch() == 0
    opens = "SELECT count(*) FROM device_commands_log WHERE command = 'open' AND tenant_id = $1"
    assert await well.admin.fetchval(opens, well.ctx["tenant"]) == 1
    assert await well.states(run) == (["released", "released"] if flag == "true" else [])
    if flag == "true":
        assert await _balance(well.ctx) == (80, 0, 920)


async def test_two_runs_approved_for_one_deficit_water_the_field_once(well):
    """With the real owner: the second decision was made before the first run was on record."""
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    first = await well.request("open", start=opened)
    with pytest.raises(HTTPException) as err:
        await well.request("open", start=opened)
    assert err.value.status_code == 409
    assert err.value.detail["code"] == "AQUIFER_FIELD_WATER_ALREADY_HELD"
    assert await well.dispatch() == 1
    await well.device_ack(first, opened)
    await well.act("close", opened + 20 * MIN)
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 80.0)
    await well.sweep()
    with pytest.raises(HTTPException) as err:  # decided within the clocks' tolerance of the record
        await well.request("open")
    assert err.value.detail["code"] == "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED"
    assert await well.dispatch() == 0
    assert await _balance(well.ctx) == (80, 0, 920)


async def test_a_run_ended_by_its_end_of_opening_close_settles_once(well):
    """ADR-0048: the actuator closes the valve itself, and that CLOSE belongs to no plan."""
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    run = await well.act("open", opened)
    for state, acked, status in (
        ("device_acked", opened + 20 * MIN, "sent"),
        (None, None, "close_asked_again"),
    ):
        await well.raw_command(
            "close", opened + 20 * MIN, state, acked, status=status, triggered_by="open_end"
        )
    waiting = _one(await well.sweep(), run)["water_reservation"]
    assert waiting["status"] == "provisional_unconfirmed" and waiting["reservation_held"] is True
    assert await well.states(run) == ["active", "active"]
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 80.0)
    assert _one(await well.sweep(), run)["water_reservation"]["status"] == "settled"
    await well.sweep()
    assert len(await well.booked(run)) == 1
    assert await _balance(well.ctx) == (80, 0, 920)


@pytest.mark.parametrize(("closed_after", "ends_the_run"), [(59, True), (61, False)])
async def test_a_close_confirmed_too_late_keeps_the_planned_water(well, closed_after, ends_the_run):
    """The CLOSE that ends a run is confirmed within the longest opening (30 minutes) and 30 more.
    After a longer outage a good meter reading settles nothing, and the field waits for a person."""
    await _budget(well.ctx, "1000")
    opened = _ago(90)
    run, _ = await well.irrigate(opened, minutes=closed_after)
    await well.metered(opened - 2 * MIN, opened + (closed_after + 2) * MIN, 80.0)
    item = _one(await well.sweep(), run)
    if ends_the_run:
        assert item["outcome"] == "settled", item
        assert await _balance(well.ctx) == (80, 0, 920)
        return
    assert (item["outcome"], item["reasons"][0]) == ("unsettled", "NO_DEVICE_CONFIRMED_CLOSE")
    assert await well.booked(run) == []
    assert await well.states(run) == ["active", "active"]
    proven, held, _ = await _balance(well.ctx)
    assert proven == 0 and held >= 100, "the planned 100 m3, not the metered 80"
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")


async def test_a_refused_reading_after_an_unreserved_run_was_booked_counts_nowhere(
    well, monkeypatch
):
    flag = "AUTOMATIC_IRRIGATION_RESERVATION_ENABLED"
    await _budget(well.ctx, "1000")
    await well.capability(50.0)
    opened = _ago(60)
    monkeypatch.setenv(flag, "false")
    run, _ = await well.irrigate(opened)
    monkeypatch.setenv(flag, "true")
    await well.flow(opened)
    await well.sweep()
    left = (await _balance(well.ctx))[2]
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 5000.0)  # above the hardware limit
    await well.sweep()
    assert 989 < left < 991 and (await _balance(well.ctx))[2] == left


# ── evidence the sweep refuses (ADR-0049): the water stays held, named and counted ──────────
async def _held(well, run, reason, m3):
    """The run books nothing, keeps its reservation, and says which measurement was refused."""
    water = _one(await well.sweep(), run)["water_reservation"]
    assert water["status"] == "held_measurement_refused", water
    assert water["reservation_held"] is True and reason in water["refused_reasons"]
    assert water["refused_m3"] == m3
    assert water["flags"] == ["AQUIFER_MEASUREMENT_REFUSED", "AQUIFER_SETTLEMENT_REQUIRED"]
    assert await well.states(run) == ["active", "active"]
    used, reserved, _ = await _balance(well.ctx)
    assert used == 0 and reserved >= 100
    return water


async def test_an_impossible_volume_keeps_the_reservation(well, caplog):
    await _budget(well.ctx, "1000")
    await well.capability(50.0)
    run, _ = await well.irrigate(_ago(60))
    await well.metered(_ago(62), _ago(38), 5000.0)
    await _held(well, run, "VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT", "5000.0")
    with caplog.at_level("WARNING"):
        await well.tick()
    assert any("held_measurement_refused" in r.getMessage() for r in caplog.records)


async def test_a_stuck_meter_is_never_zero_use(well):
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    await well.flow(opened)
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 0.0)
    await _held(well, run, "METER_ZERO_WHILE_FLOW_MEASURED", "0.0")


async def test_a_shared_meter_keeps_the_reservation(well):
    await _budget(well.ctx, "1000")
    valve, twin = await well.second_valve(), f"{well.meter}-b"
    await well.add_device(twin, "water_meter", well.tenant, well.field_id, valve)
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    await well.raw_command(
        "open", opened, "device_acked", opened, device=valve, triggered_by="rule"
    )
    await well.raw_command(
        "close", opened + 20 * MIN, "device_acked", opened + 20 * MIN, device=valve
    )
    for minute, total in ((-2, 1000.0), (22, 1090.0)):
        for device in (well.meter, twin):
            await well.reading("water_meter_total", total, "m3", opened + minute * MIN, device)
    await _held(well, run, "METER_SHARED_WITH_OVERLAPPING_VALVE", "90.0")


async def test_a_manual_irrigation_of_the_same_time_keeps_the_reservation(well):
    await _budget(well.ctx, "1000")
    opened = _ago(60)
    await well.manual(opened, opened + 20 * MIN, "verified")
    run, _ = await well.irrigate(opened)
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 90.0)
    await _held(well, run, "MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW", "90.0")


async def test_a_manual_irrigation_holds_a_run_that_only_waited_for_the_share(well):
    """Verified but unbooked water (no efficiency) and a full share: then a person books it too."""
    await _budget(well.ctx, "110")
    await well.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct = NULL WHERE field_id = $1", well.field_id
    )
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 130.0)
    water = _one(await well.sweep(), run)["water_reservation"]
    assert water["status"] == "pending_share_exceeded"
    await well.manual(opened, opened + 20 * MIN, "reconciled")
    await well.admin.execute(
        "UPDATE irrigation_water_allocations SET daily_allocation_m3 = 500, budget_version = 'v2'"
        " WHERE tenant_id = $1",
        well.ctx["tenant"],
    )
    await _held(well, run, "MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW", "130.0")


async def test_a_refused_reading_after_settlement_is_named_and_not_counted(well):
    await _budget(well.ctx, "1000")
    await well.capability(50.0)
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    await well.flow(opened)
    first = _one(await well.sweep(), run)["water_reservation"]
    left = (await _balance(well.ctx))[2]
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 5000.0)
    late = _one(await well.sweep(), run)["water_reservation"]
    assert late["proven_m3"] == first["proven_m3"]
    assert late["correction"]["later_refused"] == ["VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT"]
    assert "AUTOMATIC_USE_EXCEEDED_RESERVATION" not in late["flags"]
    assert (await _balance(well.ctx))[2] == left, "an impossible volume was charged to the well"


async def test_an_old_booked_run_that_still_holds_water_is_settled_once(well):
    """No age limit: the share is raised ten days after a run used more than it."""
    await _budget(well.ctx, "110")
    run, _ = await well.irrigate(_ago(60))
    await well.metered(_ago(62), _ago(38), 130.0)
    await well.sweep()
    assert [b["status"] for b in await well.booked(run)] == ["reconciled"]
    later = _ago(-10 * 24 * 60)
    items = await well.sweep(now=later)
    assert [i["command_id"] for i in items] == [run["command_id"]], items
    assert items[0]["water_reservation"]["status"] == "pending_share_exceeded"
    await well.admin.execute(
        "UPDATE irrigation_water_allocations SET daily_allocation_m3 = 200, budget_version = 'v2'"
        " WHERE tenant_id = $1",
        well.ctx["tenant"],
    )
    assert _one(await well.sweep(now=later), run)["water_reservation"]["status"] == "settled"
    assert await well.sweep(now=later) == []


# ── an OPEN the actuator refused before sending it (the receipt is its only trace) ──────────
ALREADY_HELD = (409, "AQUIFER_FIELD_WATER_ALREADY_HELD")


async def _planted_in_decision(well, sql, *args):
    """A change of the owner's rows that only time or another actor would make."""
    conn = await asyncpg.connect(well.decision_dsn)
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            return await conn.execute(sql, *args)
    finally:
        await conn.close()


async def _receipt_settled(well, run, minutes=2):
    """Time passes: the receipt is no longer so new that another actuator may still be sending."""
    moved = await _planted_in_decision(
        well,
        "UPDATE decision_execution_requests SET received_at = received_at"
        " - make_interval(mins => $2) WHERE execution_request_id = $1 AND received_at IS NOT NULL",
        run["command_id"],
        minutes,
    )
    assert moved == "UPDATE 1"


async def _refused_request(well) -> tuple[int, str]:
    with pytest.raises(HTTPException) as err:
        await well.request("open")
    return err.value.status_code, err.value.detail["code"]


async def _device(well, sets):
    await well.admin.execute(f"UPDATE iot_devices SET {sets} WHERE device_id = $1", well.actuator)


async def _refuse(well, run, why):
    """Put the world in the state in which the actuator refuses the queued OPEN ``run``."""
    if why == "device_not_online":
        await _device(well, "status = 'offline'")
    elif why == "device_telemetry_stale":
        await _device(well, "last_seen_at = now() - interval '2 hours'")
    elif why == "killswitch":
        await well.admin.execute(
            "INSERT INTO actuation_killswitch (tenant_id, scope, field_id, active, reason)"
            " VALUES ($1::uuid, 'field', $2, true, 'stop')",
            well.tenant,
            well.field_id,
        )
    elif why == "device_already_open":
        await well.raw_command("open", _ago(1), "published", triggered_by="rule")
    elif why == "superseded_by_close":
        await well.raw_command("close", _ago(-1), "published", triggered_by="rule")
    elif why == "duration_exceeds_plan_window":
        await _planted_in_decision(
            well,
            "UPDATE decision_execution_plans SET planned_end = now() + interval '5 minutes'"
            " WHERE execution_plan_id = $1",
            run["plan_id"],
        )
    elif why == "refused_risk":
        await _planted_in_decision(
            well,
            "UPDATE decision_execution_requests SET command_payload = command_payload"
            ' || \'{"risk_level": "CRITICAL"}\' WHERE execution_request_id = $1',
            run["command_id"],
        )
    else:
        assert why == "target_mismatch"
        await _planted_in_decision(
            well,
            "UPDATE decision_execution_requests SET target_id = 'another-valve'"
            " WHERE execution_request_id = $1",
            run["command_id"],
        )


async def _undo(well):
    await _device(well, "status = 'online', last_seen_at = now()")
    await well.admin.execute(
        "DELETE FROM actuation_killswitch WHERE tenant_id = $1::uuid", well.tenant
    )
    await well.admin.execute(
        "DELETE FROM device_commands_log WHERE tenant_id = $1::uuid AND triggered_by = 'rule'",
        well.tenant,
    )
    well.actuator_mod._closes.clear()


@pytest.mark.parametrize(
    "why",
    [
        "device_not_online",
        "device_telemetry_stale",
        "killswitch",
        "device_already_open",
        "superseded_by_close",
        "duration_exceeds_plan_window",
        "refused_risk",
        "target_mismatch",
    ],
)
async def test_an_open_refused_before_it_was_sent_returns_its_water(well, why):
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    await _refuse(well, run, why)
    try:
        assert await well.dispatch() == 1
        opens = (
            "SELECT count(*) FROM device_commands_log WHERE payload ->> 'execution_plan_id' = $1"
        )
        assert await well.admin.fetchval(opens, run["plan_id"]) == 0
        # Another actuator that took the same request a moment ago may still be sending it.
        assert await _refused_request(well) == ALREADY_HELD
        assert await well.sweep() == [] and await well.states(run) == ["reserved", "reserved"]
        await _receipt_settled(well, run)
        assert await well.sweep() == []
        assert await well.states(run) == ["cancelled", "cancelled"]
        assert await _balance(well.ctx) == (0, 0, 1000)
    finally:
        await _undo(well)
    second = await well.request("open")
    assert await well.states(second) == ["reserved", "reserved"]


async def test_the_next_request_for_the_field_does_not_wait_for_the_sweep(well):
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    await _refuse(well, run, "device_not_online")
    assert await well.dispatch() == 1
    await _undo(well)
    await _receipt_settled(well, run)
    second = await well.request("open")
    assert await well.states(run) == ["cancelled", "cancelled"]
    assert await well.states(second) == ["reserved", "reserved"]
    assert (await _balance(well.ctx))[1] < Decimal("100.1")


def _held_item(items, run):
    (item,) = items
    assert item["outcome"] == "held" and item["execution_plan_id"] == run["plan_id"]
    assert item["field_id"] and item["held_since"] and item["water_reservation"]["reservation_held"]
    assert item["dispatch_authorization_id"] == run["authorization_id"]
    return item["reasons"]


async def test_a_publish_without_an_answer_keeps_its_water_and_is_listed(well, monkeypatch, caplog):
    await _budget(well.ctx, "1000")
    run = await well.request("open")

    async def no_answer(*_a, before_publish, **_k):
        assert await before_publish()  # It reached the broker boundary without an ensuing PUBACK.
        return None

    monkeypatch.setattr(well.actuator_mod, "send_mqtt_command", no_answer)
    assert await well.dispatch() == 1
    await _receipt_settled(well, run)
    assert await well.sweep() == [], "its acknowledgement may still come"
    await well.admin.execute(
        "UPDATE device_commands_log SET ack_deadline = now() - interval '1 minute'"
        " WHERE command_id = $1",
        run["command_id"],
    )
    for _ in range(2):
        assert _held_item(await well.sweep(), run) == [
            "OPENING_NOT_ANSWERED:queued:publish_outcome_unknown"
        ]
    assert await _refused_request(well) == ALREADY_HELD
    assert await well.states(run) == ["reserved", "reserved"]
    with caplog.at_level("WARNING"):
        await well.tick()
        await well.tick()
    said = [r for r in caplog.records if "OPENING_NOT_ANSWERED" in r.getMessage()]
    assert len(said) == 1 and well.field_id in said[0].getMessage()  # once, until it changes


async def test_an_expired_open_is_listed_with_its_field(well):
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    assert await well.dispatch() == 1
    await well.admin.execute(
        "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now(),"
        " delivery_reason = 'publication_unconfirmed' WHERE command_id = $1",
        run["command_id"],
    )
    assert _held_item(await well.sweep(), run) == [
        "OPENING_NOT_ANSWERED:expired:publication_unconfirmed"
    ]


# ── settled by a person (ADR-0058, §12) ─────────────────────────────────────────────────────
WINDOW_OVER = -24 * 60


async def _unanswered(well, share="1000"):
    """An opening the device never answered: nobody can tell what became of its water."""
    await _budget(well.ctx, share)
    run = await well.request("open")
    assert await well.dispatch() == 1
    await well.admin.execute(
        "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now(),"
        " delivery_reason = 'publication_unconfirmed' WHERE command_id = $1",
        run["command_id"],
    )
    return run


async def _agronomist(well, person="u-ops"):
    async with well.admin.transaction():
        await _scope(well.admin, well.ctx["tenant"])
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
            " actor_user_id, reason) VALUES ($1::uuid, $2, 'irrigation', 'grant', 'u-owner', 'holds the licence')",
            well.tenant,
            person,
        )


async def _states_it(well, run, *, now=WINDOW_OVER, at=None, tenant=None, user=None, **said):
    from api.irrigation_automatic_reservation import settle_by_statement
    from api.irrigation_models import HeldWaterStatement

    said = {"opened": False, "note": "walked to the valve: shut and dry", **said}
    statement = HeldWaterStatement(
        execution_plan_id=run["plan_id"], valve_checked_closed=True, **said
    )
    user = user or well._user(tenant)
    return await settle_by_statement(user, statement, now=at or _ago(now))


async def _depletion(well, days=0, by="u-person", decision=None):
    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, created_by,"
        " decision) VALUES ($1::uuid, $2, current_date + $3::int, 12, $4, $5)",
        well.tenant,
        well.field_id,
        days,
        by,
        decision,
    )


async def _device_answers_late(well, run):
    """What the actuator writes when a signed answer comes to a command it had still open past its
    deadline. A command somebody's list closed before that keeps no trace of the answer (ADR-0058)."""
    await well.admin.execute(
        "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now(),"
        " delivery_reason = 'ack_after_expiry' WHERE command_id = $1",
        run["command_id"],
    )


async def _refused_statement(well, run, **said):
    with pytest.raises(HTTPException) as refused:
        await _states_it(well, run, **said)
    return refused.value.status_code, refused.value.detail


METERED = {"opened": True, "used_m3": 60, "basis": "meter"}


async def test_a_person_who_found_the_valve_never_opened_frees_the_field_and_the_share(well):
    run = await _unanswered(well)
    await _agronomist(well)
    assert await _refused_request(well) == ALREADY_HELD
    said = await _states_it(well, run)
    assert said["water_reservation"]["status"] == "released_as_stated"
    assert await well.admin.fetchval(
        "SELECT count(*) = 2 FROM irrigation_resource_reservation_events e"
        " JOIN irrigation_resource_reservations r USING (tenant_id, reservation_id)"
        " WHERE r.execution_ref_id = $1 AND e.event_type = 'cancelled'"
        " AND e.payload ->> 'reason' = 'never_opened_stated_by:u-ops'",
        run["authorization_id"],
    ), "who gave the water back stays on its log"
    assert await well.states(run) == ["cancelled", "cancelled"]
    assert await _balance(well.ctx) == (0, 0, 1000)
    again = await _states_it(well, run)
    assert again["replay"] is True, "an answer that was lost"
    await _agronomist(well, "u-second")
    second = well._user()
    second = type(second)(
        user_id="u-second", tenant_id=second.tenant_id, role=second.role, name_ar=second.name_ar
    )
    assert await _refused_statement(well, run, user=second) == (
        409,
        "AQUIFER_SETTLEMENT_WRITTEN_ONCE",
    ), "another person's words are not the first one's answer"
    assert await _refused_statement(well, run, **METERED) == (
        409,
        "AQUIFER_SETTLEMENT_WRITTEN_ONCE",
    )
    await well.request("open")


@pytest.mark.parametrize("basis,m3", [("meter", 60), ("meter", 130), ("estimate", 101)])
async def test_the_stated_volume_is_booked_and_the_field_waits_for_its_balance(well, basis, m3):
    from api.water_ledger_compute import last_entry_day

    run = await _unanswered(well)
    await _agronomist(well)
    insert = (
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, created_by)"
        " VALUES ($1::uuid, $2, $3::date + $4::int, 12, 'u-person')"
    )
    tomorrow = last_entry_day()
    # Stated before anyone knew what this opening used: it cannot hold its water.
    await well.admin.execute(insert, well.tenant, well.field_id, tomorrow, 0)
    said = await _states_it(well, run, opened=True, used_m3=m3, basis=basis)
    water = said["water_reservation"]
    assert (water["status"], water["quality"]) == ("settled", f"stated_by_person:{basis}")
    assert ("AUTOMATIC_USE_EXCEEDED_RESERVATION" in water["flags"]) is (m3 > 100.1)
    assert await _balance(well.ctx) == (m3, 0, 1000 - m3)
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")
    # A balance stated for a day before the opening holds none of its water, nor does one with a
    # date that no entry may have.
    for days in (-30, 1):
        await well.admin.execute(insert, well.tenant, well.field_id, tomorrow, days)
        assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")
    await well.admin.execute(
        "UPDATE water_ledger SET depletion_mm = 13, created_at = now()"
        " WHERE field_id = $1 AND ledger_date = $2",
        well.field_id,
        tomorrow,
    )
    assert await _refused_request(well) == (409, "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED")
    await well.admin.execute(
        "UPDATE water_ledger SET created_at = created_at - interval '2 minutes' WHERE field_id = $1",
        well.field_id,
    )
    async with well.admin.transaction():  # time passes; the log itself is append-only
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            "UPDATE irrigation_resource_reservation_events SET occurred_at = occurred_at"
            " - interval '3 minutes' WHERE payload ->> 'attempt_state' = 'stated_by_person'"
            " AND payload ->> 'field_id' = $1",
            well.field_id,
        )
    await well.request("open")


async def test_a_statement_is_refused_by_name_and_changes_nothing(well):
    run = await _unanswered(well)
    code, detail = await _refused_statement(well, run)
    assert (code, detail["error"]) == (403, "specialty_required")
    await _agronomist(well)
    ends = await well.admin.fetchval(
        "SELECT max(upper(active_interval)) FROM irrigation_resource_reservations"
        " WHERE execution_ref_id = $1",
        run["authorization_id"],
    )
    for said, answer in (
        ({"now": 0}, (409, "RESERVED_WINDOW_NOT_OVER")),
        # The two clocks may differ: the last command may still be on its way.
        ({"at": ends + dt.timedelta(seconds=30)}, (409, "RESERVED_WINDOW_NOT_OVER")),
        (
            {"opened": True, "used_m3": 99, "basis": "estimate"},
            (409, "ESTIMATE_BELOW_THE_RESERVED_VOLUME"),
        ),
        ({"tenant": well.other}, (404, "NO_WATER_HELD_FOR_THIS_PLAN")),
    ):
        assert await _refused_statement(well, run, **said) == answer
    from core.canonical_schemas import UserRole, UserSchema

    viewer = UserSchema(user_id="u-ops", tenant_id=well.tenant, role=UserRole.VIEWER, name_ar="م")
    assert (await _refused_statement(well, run, user=viewer))[0] == 403
    assert await _refused_statement(well, {"plan_id": "nobody's"}) == (
        404,
        "NO_WATER_HELD_FOR_THIS_PLAN",
    )
    assert await well.states(run) == ["reserved", "reserved"]
    assert await well.admin.fetchval(
        "SELECT count(*) = 0 FROM irrigation_resource_reservation_events"
        " WHERE payload ->> 'attempt_state' = 'stated_by_person' AND payload ->> 'field_id' = $1",
        well.field_id,
    )


async def test_nobody_settles_anything_while_nothing_reads_the_evidence(well, monkeypatch):
    run = await _unanswered(well)
    await _agronomist(well)
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", "false")
    assert await _refused_statement(well, run) == (409, "AUTOMATIC_IRRIGATION_SETTLEMENT_OFF")
    assert await well.states(run) == ["reserved", "reserved"]


async def _receipt_alone(well, run):
    """The run is on record and the command's row no longer says so."""
    async with well.admin.transaction():
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now(),"
            " device_acked_at = NULL WHERE command_id = $1",
            run["command_id"],
        )


@pytest.mark.parametrize("record", ["late answer", "receipt", "meter", "flow"])
async def test_never_opened_is_refused_whatever_record_says_otherwise(well, record):
    await _agronomist(well)
    if record == "receipt":
        await _budget(well.ctx, "1000")
        run, _ = await well.irrigate(_ago(60))
        await well.sweep()
        await _receipt_alone(well, run)
        why = "DEVICE_CONFIRMED_THE_OPENING"
    else:
        run = await _unanswered(well)
        why = "METER_RAN_IN_THE_RESERVED_WINDOW"
        starts = await well.admin.fetchval(
            "SELECT min(lower(active_interval)) FROM irrigation_resource_reservations"
            " WHERE execution_ref_id = $1",
            run["authorization_id"],
        )
    if record == "late answer":
        await _device_answers_late(well, run)
        why = "DEVICE_ANSWERED_AFTER_THE_DEADLINE"
    elif record == "meter":
        # Water before the window is another irrigation's, and a still meter says nothing ran.
        await well.reading("water_meter_total", 900.0, "m3", starts - 30 * MIN)
        for step in (5, 10):
            await well.reading("water_meter_total", 1000.0, "m3", starts + step * MIN)
        assert await _refused_statement(well, run, now=0) == (409, "RESERVED_WINDOW_NOT_OVER")
        async with well.admin.transaction():
            assert await _opened_on_record(well, run) is None
        await well.reading("water_meter_total", 1080.0, "m3", starts + 15 * MIN)
        await _meter_measures(well, "another-valve")
        assert await _opened_on_record(well, run) is None, "it is another valve's meter"
        await _meter_measures(well, well.actuator)
    elif record == "flow":
        await well.reading("water_flow_rate", 0.0, "m3/h", starts + 5 * MIN)
        assert await _opened_on_record(well, run) is None
        await well.reading("water_flow_rate", 30.0, "m3/h", starts + 6 * MIN)
    held = await well.states(run)
    assert await _refused_statement(well, run) == (409, why)
    assert await well.states(run) == held
    # What it proves is that it opened, not how much ran: a meter's figure may still be nothing.
    said = await _states_it(well, run, opened=True, used_m3=0, basis="meter")
    assert said["water_reservation"]["status"] == "settled"
    ran = record in ("meter", "flow")
    assert ("METER_RAN_IN_THE_RESERVED_WINDOW" in said["water_reservation"]["flags"]) is ran
    if ran:
        # The well has it back on the person's word; the field waits for its balance.
        assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")
    elif record == "late answer":
        await well.request("open")


@pytest.mark.parametrize(
    "readings,ran",
    [
        # Every quarter of an hour: the rise lies between two readings and only one is inside.
        (((-20, 0), (-5, 0), (10, 80), (25, 80)), True),
        (((-9, 0), (5, 80)), True),
        (((-2, 0), ("end", 5, 80)), True),
        ((("end", -5, 0), ("end", 5, 80)), True),
        # Exactly as far from the window as a reading may be.
        (((-10, 0), (5, 80)), True),
        ((("end", -5, 0), ("end", 10, 80)), True),
        # A meter that started again from nothing.
        (((2, 900), (6, 3)), True),
        # Before the window, after it, and too far from it to tell.
        (((-9, 0), (-2, 80), (5, 80)), False),
        ((("end", -3, 0), ("end", 3, 0), ("end", 8, 80)), False),
        (((-11, 0), (5, 80), (9, 80)), False),
        ((("end", -5, 0), ("end", 12, 80)), False),
        # Two readings of one moment, stored the higher first: a total only grows.
        (((-2, 80), (-2, 0), (5, 80)), False),
    ],
)
async def test_the_meter_is_read_on_both_sides_of_the_window(well, readings, ran):
    run = await _unanswered(well)
    await _agronomist(well)
    window = await well.admin.fetchrow(
        "SELECT min(lower(active_interval)) AS a, max(upper(active_interval)) AS b"
        " FROM irrigation_resource_reservations WHERE execution_ref_id = $1",
        run["authorization_id"],
    )
    for reading in readings:
        side = window["b"] if reading[0] == "end" else window["a"]
        await well.reading(
            "water_meter_total", 1000.0 + reading[-1], "m3", side + reading[-2] * MIN
        )
    if not ran:
        assert (await _states_it(well, run))["water_reservation"]["status"] == "released_as_stated"
        return
    assert await _refused_statement(well, run) == (409, "METER_RAN_IN_THE_RESERVED_WINDOW")


async def _statements(well):
    rows = await well.admin.fetch(
        "SELECT payload FROM irrigation_resource_reservation_events WHERE payload ->> 'field_id' = $1"
        " AND payload ->> 'attempt_state' = 'stated_by_person' ORDER BY occurred_at",
        well.field_id,
    )
    return [json.loads(row["payload"]) for row in rows]


NO_WATER = {"opened": True, "used_m3": 0, "basis": "meter"}


async def _window(well, run):
    return await well.admin.fetchrow(
        "SELECT min(lower(active_interval)) AS a, max(upper(active_interval)) AS b"
        " FROM irrigation_resource_reservations WHERE execution_ref_id = $1",
        run["authorization_id"],
    )


async def test_each_series_of_readings_is_compared_with_itself_only(well):
    """Two meters on one valve, and a meter that also tells the flow: neither is the other's rise."""
    run = await _unanswered(well)
    await _agronomist(well)
    window = await _window(well, run)
    await well.admin.execute(
        "INSERT INTO iot_devices (device_id, tenant_id, field_id, name, type, metadata)"
        " SELECT device_id || '-b', tenant_id, field_id, name, type, metadata"
        " FROM iot_devices WHERE device_id = $1",
        well.meter,
    )
    for step in (1, 5):
        await well.reading("water_meter_total", 1000.0, "m3", window["a"] + step * MIN)
        await well.reading("water_flow_rate", 0.0, "m3/h", window["a"] + (step + 1) * MIN)
        await well.reading(
            "water_meter_total", 55.0, "m3", window["a"] + (step + 2) * MIN, well.meter + "-b"
        )
    assert (await _states_it(well, run))["water_reservation"]["status"] == "released_as_stated"


async def test_a_confirmed_run_said_to_have_used_nothing_is_flagged_when_its_meter_ran(well):
    await _budget(well.ctx, "1000")
    run, _ = await well.irrigate(_ago(60))
    window = await _window(well, run)
    await well.reading("water_meter_total", 1000.0, "m3", window["a"] + 1 * MIN)
    await well.reading("water_meter_total", 1080.0, "m3", window["a"] + 5 * MIN)
    await _agronomist(well)
    said = await _states_it(well, run, **NO_WATER)
    assert "METER_RAN_IN_THE_RESERVED_WINDOW" in said["water_reservation"]["flags"]
    again = await _states_it(well, run, **NO_WATER)
    assert again["replay"], "an answer that was lost"
    assert again["water_reservation"]["flags"] == ["METER_RAN_IN_THE_RESERVED_WINDOW"]


async def test_that_no_water_ran_is_not_taken_before_the_meters_next_reading(well):
    run = await _unanswered(well)
    await _agronomist(well)
    ends = (await _window(well, run))["b"]
    early = {"at": ends + 11 * MIN}
    for said in ({}, NO_WATER):
        assert await _refused_statement(well, run, **early, **said) == (
            409,
            "METER_BRACKET_STILL_OPEN",
        )
    assert await _statements(well) == []
    told = await _states_it(well, run, at=ends + 11 * MIN + dt.timedelta(seconds=1))
    assert told["water_reservation"]["status"] == "released_as_stated"


async def test_a_volume_does_not_wait_for_the_meters_next_reading(well):
    run = await _unanswered(well)
    await _agronomist(well)
    ends = (await _window(well, run))["b"]
    said = await _states_it(well, run, at=ends + 2 * MIN, **METERED)
    assert said["water_reservation"]["status"] == "settled"


async def test_a_meter_read_after_the_statement_is_recorded_when_it_is_stated_again(well):
    """The water stays held, its field having moved to another well, so the statement can be repeated."""
    from tests_v9.test_automatic_irrigation_reservation_live_pg import _reassign

    run = await _unanswered(well)
    await _agronomist(well)
    await _reassign(well.ctx, _ago(120))
    for _ in range(2):
        said = await _states_it(well, run, **NO_WATER)
        assert said["water_reservation"]["status"] == "held_source_changed"
    assert [s.get("against_record") for s in await _statements(well)] == [None]
    starts = (await _window(well, run))["a"]
    await well.reading("water_meter_total", 1000.0, "m3", starts + 1 * MIN)
    await well.reading("water_meter_total", 1080.0, "m3", starts + 5 * MIN)
    for _ in range(2):
        said = await _states_it(well, run, **NO_WATER)
        assert "METER_RAN_IN_THE_RESERVED_WINDOW" in said["water_reservation"]["flags"]
    against = [s.get("against_record") for s in await _statements(well)]
    assert against == [None, ["METER_RAN_IN_THE_RESERVED_WINDOW"]]
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")


async def test_water_flowing_only_beside_the_window_is_another_irrigations(well):
    run = await _unanswered(well)
    await _agronomist(well)
    window = await well.admin.fetchrow(
        "SELECT min(lower(active_interval)) AS a, max(upper(active_interval)) AS b"
        " FROM irrigation_resource_reservations WHERE execution_ref_id = $1",
        run["authorization_id"],
    )
    await well.reading("water_flow_rate", 30.0, "m3/h", window["a"] - 5 * MIN)
    await well.reading("water_flow_rate", 30.0, "m3/h", window["b"] + 5 * MIN)
    assert (await _states_it(well, run))["water_reservation"]["status"] == "released_as_stated"


async def _record_of_a_run(well, authorization, plan, *states):
    """A run on record with these receipts, written as its owner would."""
    async with well.admin.transaction():
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        run = await well.admin.fetchval(
            "INSERT INTO as_applied_irrigation_runs (tenant_id, field_id, season_id, machine_id,"
            " controller_id, decision_id, authorization_id, execution_plan_id, plan_digest,"
            " planned_depth_mm, planned_volume_m3, planned_area_ha, irrigation_capability_digest,"
            " commissioning_certification_digest, decision_content_digest)"
            " VALUES ($1::uuid, 'another-field', 's', gen_random_uuid(), gen_random_uuid(), 'd',"
            " $2, $3, $4, 5, 50, 1, $4, $4, $4) RETURNING id",
            well.tenant,
            authorization,
            plan,
            "a" * 64,
        )
        for number, state in enumerate(states):
            await well.admin.execute(
                "INSERT INTO as_applied_irrigation_receipts (tenant_id, run_id, controller_id,"
                " receipt_id, state, sequence_number, observed_at, controller_command_digest,"
                " payload_digest, receipt_digest) SELECT tenant_id, id, controller_id, $2, $2, $3,"
                " now() - interval '1 hour', $4, $4, $5 FROM as_applied_irrigation_runs WHERE id = $1",
                run,
                state,
                number,
                "a" * 64,
                uuid.uuid4().hex * 2,
            )


async def _another_run_opened(well, run):
    await _record_of_a_run(well, "another-authorization", "another-plan", "running")


async def _its_own_run_ended_without_an_opening(well, run):
    await _record_of_a_run(well, run["authorization_id"], run["plan_id"], "completed")


async def _another_plan_opened_its_valve(well, run):
    await well.raw_command("open", _ago(60), "device_acked", _ago(60), "another-valve")
    async with well.admin.transaction():
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            'UPDATE device_commands_log SET payload = payload || \'{"execution_plan_id": "another"}\''
            " WHERE tenant_id = $1::uuid AND device_id = 'another-valve'",
            well.tenant,
        )


async def _its_meter_now_stands_in_another_field(well, run):
    starts = (await _window(well, run))["a"]
    await well.reading("water_meter_total", 1000.0, "m3", starts + 1 * MIN)
    await well.reading("water_meter_total", 1080.0, "m3", starts + 5 * MIN)
    assert await _opened_on_record(well, run) == "METER_RAN_IN_THE_RESERVED_WINDOW"
    other = f"f-{uuid.uuid4().hex}"
    await well.admin.execute(
        "INSERT INTO fields (field_id, tenant_id, name) VALUES ($1, $2::uuid, 'x')",
        other,
        well.tenant,
    )
    await well.admin.execute(
        "UPDATE iot_devices SET field_id = $2 WHERE device_id = $1", well.meter, other
    )


@pytest.mark.parametrize(
    "elsewhere",
    [
        _another_run_opened,
        _its_own_run_ended_without_an_opening,
        _another_plan_opened_its_valve,
        _its_meter_now_stands_in_another_field,
    ],
)
async def test_what_does_not_say_that_this_valve_opened_blocks_no_statement(well, elsewhere):
    run = await _unanswered(well)
    await _agronomist(well)
    await elsewhere(well, run)
    assert await _opened_on_record(well, run) is None
    assert (await _states_it(well, run))["water_reservation"]["status"] == "released_as_stated"


async def test_a_person_s_statement_about_a_run_is_no_other_dose_of_that_run(well):
    from api.irrigation_automatic_reservation import (
        AutomaticReservationRefused,
        _refuse_a_second_dose,
    )

    run = await _unanswered(well)
    await _agronomist(well)
    await _states_it(well, run, **METERED)
    asked = {
        "tenant_id": well.tenant,
        "dispatch_authorization_id": "next-opening",
        "field_id": well.field_id,
        "decided_at": _ago(300),
        "now": dt.datetime.now(dt.UTC),
    }
    async with well.admin.transaction():
        await _refuse_a_second_dose(well.admin, **asked, own_plan_id=run["plan_id"])
        with pytest.raises(AutomaticReservationRefused) as refused:
            await _refuse_a_second_dose(well.admin, **asked, own_plan_id="another-plan")
    assert refused.value.detail["code"] == "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED"


async def test_a_confirmed_opening_is_a_record_before_any_sweep_read_it(well):
    await _budget(well.ctx, "1000")
    run, _ = await well.irrigate(_ago(60))
    await _agronomist(well)
    assert await _refused_statement(well, run) == (409, "DEVICE_CONFIRMED_THE_OPENING")


async def test_a_confirmed_close_does_not_say_that_the_valve_opened(well):
    """The runner sends a CLOSE behind an opening it gives up, and the device confirms it."""
    run = await _unanswered(well)
    await _agronomist(well)
    plan = SimpleNamespace(
        tenant_id=well.tenant, execution_plan_id=run["plan_id"], run_opening=None
    )
    await well.command(plan, "close", _ago(30))
    assert (await _states_it(well, run))["water_reservation"]["status"] == "released_as_stated"


async def test_water_stated_for_one_field_stops_no_other(well):
    from api.irrigation_automatic_reservation import _OTHER_DOSE_SQL

    run = await _unanswered(well)
    await _agronomist(well)
    await _states_it(well, run, **METERED)
    ask = (uuid.UUID(well.tenant), _ago(60), "worker", [], None, "UTC")
    assert (await well.admin.fetchrow(_OTHER_DOSE_SQL, ask[0], well.field_id, *ask[1:]))["why"]
    assert await well.admin.fetchrow(_OTHER_DOSE_SQL, ask[0], "the-next-field", *ask[1:]) is None


async def test_a_figure_beyond_reason_is_not_taken(well):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        await _states_it(well, {"plan_id": "p"}, opened=True, used_m3=1_000_001, basis="meter")


async def test_a_database_that_fails_is_an_unavailable_answer(well, monkeypatch):
    import asyncpg
    from api import irrigation_automatic_reservation as module

    async def fails(*_a, **_k):
        raise asyncpg.LockNotAvailableError("canceling statement due to lock timeout")

    monkeypatch.setattr(module, "_settle_as_stated", fails)
    assert await _refused_statement(well, {"plan_id": "p"}) == (
        503,
        "AQUIFER_RESERVATION_UNAVAILABLE",
    )


async def test_a_balance_for_the_day_before_a_midnight_run_ended_frees_nothing(well, monkeypatch):
    """The window crosses the ledger's midnight: the balance must hold the water of its end."""
    run = await _unanswered(well)
    window = await well.admin.fetchrow(
        "SELECT min(lower(active_interval)) AS a, max(upper(active_interval)) AS b"
        " FROM irrigation_resource_reservations WHERE execution_ref_id = $1",
        run["authorization_id"],
    )
    # The window is moved to lie across a whole hour, and that hour made the ledger's midnight.
    hour = window["b"].astimezone(dt.UTC).replace(minute=0, second=0, microsecond=0)
    shift = hour + 2 * MIN - window["b"]
    async with well.admin.transaction():
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            "UPDATE irrigation_resource_reservations SET active_interval ="
            " tstzrange(lower(active_interval) + $2::interval, upper(active_interval) + $2::interval)"
            " WHERE execution_ref_id = $1",
            run["authorization_id"],
            shift,
        )
    west = hour.hour <= 12
    monkeypatch.setenv(
        "WATER_LEDGER_TIMEZONE", f"Etc/GMT+{hour.hour}" if west else f"Etc/GMT-{24 - hour.hour}"
    )
    await _agronomist(well)
    await _states_it(well, run, **METERED)
    day = hour.date() if west else hour.date() + dt.timedelta(days=1)
    today = await well.admin.fetchval("SELECT current_date")
    await well.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", well.field_id)
    await _depletion(well, (day - today).days - 1)
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")
    await _depletion(well, (day - today).days)
    assert (await _refused_request(well))[1] == "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED"


async def _meter_measures(well, valve):
    await well.admin.execute(
        "UPDATE iot_devices SET metadata = jsonb_build_object('measures_actuator', $2::text)"
        " WHERE field_id = $1 AND type = 'water_meter'",
        well.field_id,
        valve,
    )


async def _opened_on_record(well, run):
    from api.irrigation_automatic_reservation import _OPENED_ON_RECORD_SQL

    window = await well.admin.fetchrow(
        "SELECT min(lower(active_interval)) AS a, max(upper(active_interval)) AS b"
        " FROM irrigation_resource_reservations WHERE execution_ref_id = $1",
        run["authorization_id"],
    )
    return await well.admin.fetchval(
        _OPENED_ON_RECORD_SQL,
        uuid.UUID(well.tenant),
        run["plan_id"],
        run["authorization_id"],
        ["open"],
        well.field_id,
        window["a"],
        window["b"],
        "water_meter_total",
        "water_flow_rate",
        10 * MIN,
    )


async def test_an_estimate_equal_to_what_is_held_is_taken(well):
    run = await _unanswered(well)
    await _agronomist(well)
    held = Decimal(well.answers[run["authorization_id"]]["water_reservation"]["reserved_m3"])
    said = await _states_it(well, run, opened=True, used_m3=held, basis="estimate")
    assert said["water_reservation"]["status"] == "settled"


async def test_a_meter_that_did_not_move_asks_for_no_balance(well):
    run = await _unanswered(well)
    await _agronomist(well)
    await _states_it(well, run, opened=True, used_m3=0, basis="meter")
    assert await _balance(well.ctx) == (0, 0, 1000)
    await well.request("open")


async def test_the_workers_own_balance_does_not_free_the_field(well):
    from api.water_ledger_auto import _LEGACY_AS_APPLIED_DECISIONS, AUTO_CREATED_BY

    run = await _unanswered(well)
    await _agronomist(well)
    await _states_it(well, run, **METERED)
    await _depletion(well, 1, by=AUTO_CREATED_BY)
    await _depletion(well, 2, decision=sorted(_LEGACY_AS_APPLIED_DECISIONS)[0])
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")


async def test_the_balance_that_frees_the_field_is_for_the_ledgers_day_not_utcs(well, monkeypatch):
    run = await _unanswered(well)
    ends = await well.admin.fetchval(
        "SELECT max(upper(active_interval)) FROM irrigation_resource_reservations"
        " WHERE execution_ref_id = $1",
        run["authorization_id"],
    )
    # Whatever the hour, one of these two has another date than UTC.
    zone, hours = ("Etc/GMT+12", -12) if ends.astimezone(dt.UTC).hour < 12 else ("Etc/GMT-14", 14)
    monkeypatch.setenv("WATER_LEDGER_TIMEZONE", zone)
    await _agronomist(well)
    await _states_it(well, run, **METERED)
    day = (ends.astimezone(dt.UTC) + dt.timedelta(hours=hours)).date()
    today = await well.admin.fetchval("SELECT current_date")
    await well.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", well.field_id)
    await _depletion(well, (day - today).days - 1)
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")
    await _depletion(well, (day - today).days)
    # Known now, and later than this test's one decision was made.
    assert (await _refused_request(well))[1] == "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED"


async def test_a_figure_mistyped_above_the_share_is_replaced_by_the_next_one(well):
    run = await _unanswered(well)
    await _agronomist(well)
    said = await _states_it(well, run, opened=True, used_m3=6000, basis="meter")
    water = said["water_reservation"]
    assert (water["status"], water["reservation_held"]) == ("pending_share_exceeded", True)
    said = await _states_it(well, run, opened=True, used_m3=130, basis="meter")
    assert said["water_reservation"]["status"] == "settled"
    assert await _balance(well.ctx) == (130, 0, 870), "the typing error is still on the well"
    assert (await _states_it(well, run, opened=True, used_m3=130, basis="meter"))["replay"]
    assert await _refused_statement(well, run, opened=True, used_m3=6000, basis="meter") == (
        409,
        "AQUIFER_SETTLEMENT_WRITTEN_ONCE",
    )


async def test_what_is_still_held_counts_as_last_stated(well):
    run = await _unanswered(well, share="150")
    await _agronomist(well)
    left = []
    for m3 in (400, 200, 400):
        said = await _states_it(well, run, opened=True, used_m3=m3, basis="meter")
        assert said["water_reservation"]["status"] == "pending_share_exceeded"
        left.append(await _unbooked(well))
    assert left[0] == left[2] > left[1] > 0
    stated = await well.admin.fetch(
        "SELECT e.payload ->> 'used_m3' AS m3 FROM irrigation_resource_reservation_events e"
        " WHERE e.tenant_id = $1::uuid AND e.payload ->> 'attempt_state' = 'stated_by_person'"
        " ORDER BY e.occurred_at",
        well.tenant,
    )
    assert [float(row["m3"]) for row in stated] == [400, 200, 400], "each is on record"


async def test_a_figure_mistyped_does_not_stay_on_another_aquifer_either(well):
    """The field had moved to another well: the water counts there, as last stated."""
    from tests_v9.test_automatic_irrigation_reservation_live_pg import _reassign

    run = await _unanswered(well)
    await _agronomist(well)
    await _reassign(well.ctx, _ago(120))
    for m3 in (600, 60):
        said = await _states_it(well, run, opened=True, used_m3=m3, basis="meter")
        assert said["water_reservation"]["status"] == "held_source_changed"
        assert (await _balance(well.ctx, "other"))[2] == 1000 - m3


async def _unbooked(well):
    from api.irrigation_automatic_reservation import _UNBOOKED_USE_SQL

    row = await well.admin.fetchrow(
        "SELECT payload ->> 'aquifer_id' AS a, (payload ->> 'counts_at')::timestamptz AS t"
        " FROM irrigation_resource_reservation_events e"
        " JOIN irrigation_resource_reservations r USING (tenant_id, reservation_id)"
        " WHERE r.tenant_id = $1::uuid AND e.payload ? 'aquifer_id' LIMIT 1",
        well.tenant,
    )
    return await well.admin.fetchval(
        _UNBOOKED_USE_SQL,
        uuid.UUID(well.tenant),
        row["a"],
        row["t"] - MIN,
        row["t"] + MIN,
    )


async def test_a_statement_the_meter_overtook_is_not_what_settled_it(well):
    """Held at 130 above the share; the meter then settled 80. 130 is not the answer to repeat."""
    await _budget(well.ctx, "110")
    run, _ = await well.irrigate(_ago(60))
    await well.sweep()
    await _agronomist(well)
    said = await _states_it(well, run, opened=True, used_m3=130, basis="meter")
    assert said["water_reservation"]["status"] == "pending_share_exceeded"
    await well.metered(_ago(62), _ago(38), 80.0)
    assert _one(await well.sweep(), run)["water_reservation"]["status"] == "settled"
    assert await _balance(well.ctx) == (80, 0, 30)
    assert await _refused_statement(well, run, opened=True, used_m3=130, basis="meter") == (
        409,
        "AQUIFER_SETTLEMENT_WRITTEN_ONCE",
    )


async def test_water_that_could_not_be_given_back_is_not_answered_as_given_back(well, monkeypatch):
    from api import irrigation_automatic_reservation as module

    async def nothing(*_a, **_k):
        return []

    run = await _unanswered(well)
    await _agronomist(well)
    monkeypatch.setattr(module, "_cancel_group", nothing)
    assert await _refused_statement(well, run) == (409, "AQUIFER_SETTLEMENT_REQUIRED")


async def test_a_statement_never_goes_against_a_record(well):
    """The device confirmed this one and its meter was never read."""
    await _budget(well.ctx, "1000")
    run, _ = await well.irrigate(_ago(60))
    await well.sweep()
    assert await well.states(run) == ["active", "active"]
    await _agronomist(well)
    assert await _refused_statement(well, run) == (409, "DEVICE_CONFIRMED_THE_OPENING")
    said = await _states_it(well, run, **METERED)
    assert said["water_reservation"]["status"] == "settled"
    # A meter read later is kept beside it, and what it adds is counted on the aquifer.
    await well.metered(_ago(62), _ago(38), 80.0)
    late = _one(await well.sweep(), run)["water_reservation"]
    assert late["correction"]["later_m3"] == "80.0"
    assert late["flags"] == ["AQUIFER_SETTLEMENT_CORRECTION_REFUSED"]
    used, _, left = await _balance(well.ctx)
    assert (used, left) == (60, 920)


async def test_a_statement_below_what_was_measured_is_refused(well):
    await _budget(well.ctx, "110")
    run, _ = await well.irrigate(_ago(60))
    await well.metered(_ago(62), _ago(38), 130.0)
    await well.sweep()  # above the share: booked on the field, held on the well
    await _agronomist(well)
    assert await _refused_statement(well, run, **METERED) == (409, "STATED_LESS_THAN_WAS_MEASURED")


async def test_a_statement_is_held_against_the_larger_later_reading_too(well):
    """Its flow said 120, above the share, so the well still holds it. Then its meter said 150."""
    await _budget(well.ctx, "110")
    opened = _ago(60)
    run, _ = await well.irrigate(opened)
    for step in range(21):
        await well.reading("water_flow_rate", 360.0, "m3/h", opened + step * MIN)
    await well.sweep()
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 150.0)
    await well.sweep()
    await _agronomist(well)
    assert await _refused_statement(well, run, opened=True, used_m3=140, basis="meter") == (
        409,
        "STATED_LESS_THAN_WAS_MEASURED",
    )


async def test_a_person_without_the_farm_learns_nothing_and_settles_nothing(well, monkeypatch):
    run = await _unanswered(well)
    await _agronomist(well)
    farm = f"farm-{uuid.uuid4().hex[:8]}"
    await well.admin.execute(
        "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2::uuid)", farm, well.tenant
    )
    await well.admin.execute(
        "UPDATE fields SET farm_id = $2 WHERE field_id = $1", well.field_id, farm
    )
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "true")
    assert await _refused_statement(well, run) == (404, "NO_WATER_HELD_FOR_THIS_PLAN")
    assert await well.states(run) == ["reserved", "reserved"]
    await well.admin.execute(
        "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
        " VALUES ($1::uuid, 'u-ops', $2, 'cert')",
        well.tenant,
        farm,
    )
    said = await _states_it(well, run)
    assert said["water_reservation"]["status"] == "released_as_stated"


async def test_a_statement_reads_the_reservation_after_whoever_holds_it(well):
    """What the first one settled is what the second one sees, not what stood before it waited."""
    from api.irrigation_automatic_reservation import _cancel_group, _lock_authorization

    run = await _unanswered(well)
    await _agronomist(well)
    held = run["authorization_id"]
    async with well.admin.transaction():
        await _scope(well.admin, well.ctx["tenant"])
        await _lock_authorization(well.admin, well.tenant, held)
        first = await well.admin.fetchval("SELECT pg_backend_pid()")
        second = asyncio.create_task(_refused_statement(well, run, **METERED))
        for _ in range(100):
            if await well.admin.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted"
                " AND $1 = ANY(pg_blocking_pids(l.pid)))",
                first,
            ):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the statement did not wait for the reservation's holder")
        assert await _cancel_group(
            well.admin,
            tenant_id=well.tenant,
            dispatch_authorization_id=held,
            reason="cancelled by the first one",
        )
    assert await asyncio.wait_for(second, 20) == (409, "AQUIFER_SETTLEMENT_WRITTEN_ONCE")
    assert await _balance(well.ctx) == (0, 0, 1000)


async def test_two_people_who_state_it_at_once_settle_it_once(well):
    run = await _unanswered(well)
    await _agronomist(well)
    answers = await asyncio.gather(
        _states_it(well, run, **METERED), _states_it(well, run), return_exceptions=True
    )
    (refused,) = [a for a in answers if isinstance(a, HTTPException)]
    assert refused.detail == "AQUIFER_SETTLEMENT_WRITTEN_ONCE"
    used, held, left = await _balance(well.ctx)
    assert held == 0 and used + left == 1000 and used in (0, 60)


@pytest.mark.parametrize("reason", ["a_reason_nobody_classified", "command_id_conflict", None])
async def test_a_refusal_that_proves_nothing_keeps_its_water_and_is_listed(
    well, monkeypatch, reason
):
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    mod = well.actuator_mod

    async def refuses(**kw):
        return mod._Publication(kw["command_id"], False, False, reason)

    monkeypatch.setattr(mod, "_prepare_publication", refuses)
    assert await well.dispatch() == 1
    await _receipt_settled(well, run)
    assert _held_item(await well.sweep(), run) == [f"REFUSED_WITHOUT_PROOF:{reason or 'ok'}"]
    assert await _refused_request(well) == ALREADY_HELD
    assert await well.states(run) == ["reserved", "reserved"]


async def test_a_refusal_after_the_open_was_already_sent_proves_nothing(well):
    """Sent, then the actuator died before its receipt; on the retry the device is offline."""
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    await _refuse(well, run, "device_not_online")
    assert await well.dispatch() == 1
    await well.admin.execute(
        "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
        " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline)"
        " VALUES ($1::uuid, $2, 'open', jsonb_build_object('execution_plan_id', $3::text), 'sent',"
        " 'decision_dispatch', $4, 'published', now(), now(), now() - interval '1 minute')",
        well.tenant,
        well.actuator,
        run["plan_id"],
        run["command_id"],
    )
    await _receipt_settled(well, run)
    assert _held_item(await well.sweep(), run) == ["OPENING_NOT_ANSWERED:published"]
    assert await _refused_request(well) == ALREADY_HELD
    assert await well.states(run) == ["reserved", "reserved"]


async def test_an_actuator_frozen_after_its_claim_never_sends_an_open_whose_water_went_back(
    well, monkeypatch
):
    """It claimed and froze; another actuator refused the same request, the water went back and a
    second dose was accepted. When it wakes up it opens nothing."""
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    mod, frozen, wake = well.actuator_mod, asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(mod, "OPEN_CLAIM_MAX_AGE_SEC", 0.5)  # 45 s in the service
    validate = mod._validate_dispatch_device

    async def freezes(*args, **kw):
        answer = await validate(*args, **kw)
        if not frozen.is_set():
            frozen.set()
            await wake.wait()
        return answer

    monkeypatch.setattr(mod, "_validate_dispatch_device", freezes)
    sent = []

    class Broker(mod.MQTTClient):
        async def publish(self, topic, *_a, **_k):
            sent.append(topic)

    monkeypatch.setattr(mod, "MQTTClient", Broker)
    first = asyncio.create_task(well.dispatch())
    await asyncio.wait_for(frozen.wait(), 20)
    await _refuse(well, run, "device_not_online")
    assert await well.dispatch() == 1
    await _undo(well)
    await _receipt_settled(well, run)
    second = await well.request("open")
    assert await well.states(run) == ["cancelled", "cancelled"]
    await asyncio.sleep(0.5)
    wake.set()
    await asyncio.wait_for(first, 20)
    assert sent == [], "the OPEN of the returned water was sent"
    assert await well.states(second) == ["reserved", "reserved"]


async def test_a_request_never_taken_before_its_window_closed_returns_its_water(well):
    """The tenant kill switch leaves it queued; decision-service gives it to nobody afterwards."""
    await _budget(well.ctx, "1000")
    run = await well.request("open", start=_ago(60))
    await well.admin.execute(
        "INSERT INTO actuation_killswitch (tenant_id, scope, active, reason)"
        " VALUES ($1::uuid, 'tenant', true, 'stop')",
        well.tenant,
    )
    try:
        assert await well.dispatch() == 0
        assert await well.sweep() == [] and await well.states(run) == ["reserved", "reserved"]
        await _planted_in_decision(
            well,
            "UPDATE decision_execution_plans SET planned_end = now() - interval '2 minutes'"
            " WHERE execution_plan_id = $1",
            run["plan_id"],
        )
        assert await well.sweep() == [] and await well.states(run) == ["cancelled", "cancelled"]
    finally:
        await _undo(well)
    assert await well.dispatch() == 0  # and the owner's refusal to hand it over is what proves it


async def test_an_owner_without_the_receipt_or_without_an_answer_keeps_the_water(well, monkeypatch):
    from api import decision_service_client as client

    await _budget(well.ctx, "1000")
    run = await well.request("open")
    await _refuse(well, run, "device_not_online")
    assert await well.dispatch() == 1
    await _undo(well)
    await _receipt_settled(well, run)
    real = client.get_execution_plan_state

    async def older(plan_id, **kw):
        state = await real(plan_id, **kw)
        request = state["execution_request"]
        if request and plan_id == run["plan_id"]:
            request.pop("state"), request.pop("receipt")
        return state

    monkeypatch.setattr(client, "get_execution_plan_state", older)
    assert await well.sweep() == [] and await well.states(run) == ["reserved", "reserved"]
    assert await _refused_request(well) == ALREADY_HELD

    async def down(plan_id, **kw):
        if plan_id == run["plan_id"]:
            raise HTTPException(503, detail="decision-service unavailable")
        return await real(plan_id, **kw)

    monkeypatch.setattr(client, "get_execution_plan_state", down)
    assert await well.sweep() == [] and await _refused_request(well) == ALREADY_HELD
    monkeypatch.setattr(client, "get_execution_plan_state", real)
    assert await well.sweep() == [] and await well.states(run) == ["cancelled", "cancelled"]


async def test_a_receipt_that_arrives_while_the_same_request_is_retried(well, monkeypatch):
    """The first answer was lost. While the caller asks again the actuator refuses the OPEN and
    the sweep returns the water: at the end nothing is held and there is one command."""
    from api import decision_service_client as client

    await _budget(well.ctx, "1000")
    run = await well.request("open")
    await _refuse(well, run, "device_not_online")
    real_state, real_ask = client.get_execution_plan_state, client.create_execution_request
    seen = []

    async def before_the_request(plan_id, **kw):  # the retry read the plan before the first ask
        state = await real_state(plan_id, **kw)
        if not seen:
            seen.append("read")
            state["execution_request"] = None
        return state

    async def meanwhile(*args, **kw):
        assert await well.dispatch() == 1
        await _receipt_settled(well, run)
        assert await well.sweep() == [] and await well.states(run) == ["cancelled", "cancelled"]
        return await real_ask(*args, **kw)

    monkeypatch.setattr(client, "get_execution_plan_state", before_the_request)
    monkeypatch.setattr(client, "create_execution_request", meanwhile)
    answer = await _again(well, run)
    assert (answer["state"], answer["replay"]) == ("failed", True)
    monkeypatch.setattr(client, "create_execution_request", real_ask)
    # The other order: the water is already back when the retry reserves it again.
    seen.clear()
    assert (await _again(well, run))["state"] == "failed"
    assert await well.states(run) == ["cancelled", "cancelled", "reserved", "reserved"]
    assert await well.sweep() == []
    assert await well.states(run) == ["cancelled"] * 4
    assert await _balance(well.ctx) == (0, 0, 1000)
    await _undo(well)
    assert await well.dispatch() == 0


async def test_a_release_waits_for_the_opening_being_recorded(well):
    """The proof is read under the authorization's lock, after whoever holds it has finished."""
    from api.irrigation_automatic_reservation import _lock_authorization

    await _budget(well.ctx, "1000")
    run = await well.request("open")
    await _refuse(well, run, "device_not_online")
    assert await well.dispatch() == 1
    await _undo(well)
    await _receipt_settled(well, run)
    async with well.admin.transaction():
        await _lock_authorization(well.admin, well.tenant, run["authorization_id"])
        sweep = asyncio.create_task(well.sweep())
        await asyncio.sleep(0.7)
        assert not sweep.done()
        await well.admin.execute(
            "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
            " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline)"
            " VALUES ($1::uuid, $2, 'open', jsonb_build_object('execution_plan_id', $3::text),"
            " 'sent', 'decision_dispatch', $4, 'published', now(), now(), now() + interval '1 min')",
            well.tenant,
            well.actuator,
            run["plan_id"],
            run["command_id"],
        )
    await asyncio.wait_for(sweep, 20)
    assert await well.states(run) == ["reserved", "reserved"]


async def test_the_latest_opening_on_record_speaks_for_the_plan(well):  # noqa: F811
    """The first opening expired; a newer one was just sent and may still be answered."""
    await _budget(well.ctx, "1000")
    run = await well.request("open")
    assert await well.dispatch() == 1
    await well.admin.execute(
        "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now(),"
        " delivery_reason = 'publication_unconfirmed' WHERE command_id = $1",
        run["command_id"],
    )
    assert _held_item(await well.sweep(), run) == [
        "OPENING_NOT_ANSWERED:expired:publication_unconfirmed"
    ]
    await well.admin.execute(
        "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
        " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline)"
        " VALUES ($1::uuid, $2, 'open', jsonb_build_object('execution_plan_id', $3::text), 'sent',"
        " 'decision_dispatch', $4, 'published', now(), now(), now() + interval '5 minutes')",
        well.tenant,
        well.actuator,
        run["plan_id"],
        run["command_id"] + "-later",
    )
    assert await well.sweep() == []
    assert await well.states(run) == ["reserved", "reserved"]


def _held_opening(n):
    """As ``_account_for_held_water`` names an opening the actuator has no record of."""
    return {
        "execution_plan_id": f"plan-{n}",
        "command_id": None,
        "dispatch_authorization_id": f"authorization-{n}",
        "field_id": f"field-{n}",
        "outcome": "held",
        "reasons": ["REFUSED_WITHOUT_PROOF:timeout"],
        "water_reservation": {"flags": ["AQUIFER_SETTLEMENT_REQUIRED"]},
    }


async def test_two_held_openings_without_a_record_are_each_told_once(monkeypatch, caplog):
    from api import irrigation_closed_loop_runtime as rt
    from api import scheduler
    from core.automation_ledger import LEDGER

    async def tenants(*_a, **_k):
        return ["tenant-1"]

    async def outcomes(*_a, **_k):
        return [_held_opening(1), _held_opening(2)]

    monkeypatch.setattr(scheduler, "list_sweep_tenant_ids", tenants)
    monkeypatch.setattr(rt, "settle_tenant_dispatches", outcomes)
    monkeypatch.setattr(rt, "_REPORTED", {})
    LEDGER.clear()
    with caplog.at_level("WARNING"):
        for _ in range(3):
            assert (await rt.run_settlement_sweep(None))["held"] == 2
    said = [r.getMessage() for r in caplog.records if "REFUSED_WITHOUT_PROOF" in r.getMessage()]
    assert len(said) == 2, "each is told once, until its account changes"
    (run,) = LEDGER.recent()
    assert (run["errored"], run["evaluated"]) == (2, 0), run


# ── a sealed run of several openings holds its water once (ADR-0060) ─────────────────────────
class SealedRun:
    """A run whose openings the actuator recorded, on water reserved through the platform's route.

    The reservation is real. What decision-service would say of the sealed plan is given here:
    its own tests (``test_automatic_irrigation_runner_pg16.py``) hold that answer.
    """

    def __init__(self, well, req, count):
        self.well, self.req, self.count = well, req, count
        self.openings, self.ended = [], None

    @classmethod
    async def start(cls, well, monkeypatch, *, count=2, **window):
        run = cls(well, await well.request("open", start=_ago(65), **window), count)
        real = well.rt._read_plan_state
        run.terms = {"planned_volume_m3": 80.0, "opening_count": count, "irrigated_area_ha": 2.0}

        async def owner_says(plan_id, *, tenant_id):
            state = await real(plan_id, tenant_id=tenant_id)
            if plan_id != run.req["plan_id"]:
                return state
            return {
                **state,
                "operation_type": "automatic_irrigation",
                "constraints": run.terms,
                "execution_request": run.openings[0] if run.openings else None,
                "automatic_run": {
                    "ended_at": run.ended,
                    "openings": run.openings,
                    "opening_count": run.count,
                },
            }

        monkeypatch.setattr(well.rt, "_read_plan_state", owner_says)
        return run

    def asked(self, state="accepted", **receipt) -> dict:
        number = len(self.openings) + 1
        self.openings.append(
            {
                "run_opening": number,
                "execution_request_id": f"r-{self.req['plan_id']}-{number}",
                "target_id": self.well.actuator,
                "command_payload": {},
                "state": state,
                "receipt": receipt or None,
            }
        )
        return self.openings[-1]

    async def opens(self, at, *, minutes=10, acked=True) -> str:
        """The next opening, as the actuator records it, and its CLOSE ``minutes`` later."""
        opening = self.asked()
        plan = SimpleNamespace(
            tenant_id=self.well.tenant,
            execution_plan_id=self.req["plan_id"],
            run_opening=opening["run_opening"],
        )
        opening["execution_request_id"] = await self.well.command(plan, "open", at, acked=acked)
        if minutes:
            plan.run_opening = None  # a CLOSE belongs to no opening
            await self.well.command(plan, "close", at + minutes * MIN)
        return opening["execution_request_id"]

    async def meter(self, *readings):
        for at, m3 in readings:
            await self.well.reading("water_meter_total", 1000.0 + m3, "m3", at)

    def end(self, reason="completed"):
        self.ended = _ago(0).isoformat()

    async def sweep(self, **kw) -> dict | None:
        """The run's own line of one pass; its openings have theirs."""
        found = [i for i in await self.well.sweep(**kw) if "dispatch_authorization_id" in i]
        assert len(found) <= 1, found
        return found[0] if found else None

    async def booked(self):
        return sorted(b["m3"] for b in await self.well.booked(self.req))


async def test_a_run_settled_by_a_person_still_waits_for_the_fields_balance(well, monkeypatch):
    """One opening is on record with its 40 m3; the 60 of the other are in no balance."""
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    lost = await run.opens(_ago(40), minutes=0, acked=False)
    await well.admin.execute(
        "UPDATE device_commands_log SET delivery_state = 'expired', expired_at = now()"
        " WHERE command_id = $1",
        lost,
    )
    await run.sweep()
    assert await run.booked() == [40.0]
    await _agronomist(well)
    said = await _states_it(well, run.req, opened=True, used_m3=100, basis="meter")
    assert said["water_reservation"]["status"] == "settled"
    async with well.admin.transaction():  # the first opening was booked long before
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            "UPDATE irrigation_water_ledger_reconciliations w SET created_at = r.planned_start_at,"
            " reconciled_at = r.planned_start_at FROM as_applied_irrigation_runs r"
            " WHERE r.id = w.run_id AND r.execution_plan_id = $1",
            run.req["plan_id"],
        )
        await well.admin.execute(
            "UPDATE as_applied_irrigation_runs SET created_at = planned_start_at"
            " WHERE execution_plan_id = $1",
            run.req["plan_id"],
        )
    assert await _refused_request(well) == (409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED")


async def test_more_water_than_stated_is_counted_while_an_opening_is_unmeasured(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await _agronomist(well)
    await _states_it(well, run.req, **METERED)
    assert await _balance(well.ctx) == (60, 0, 940)
    await run.meter((_ago(62), 0), (_ago(45), 95))
    items = await well.sweep()
    assert await run.booked() == [95.0]
    assert await _balance(well.ctx) == (60, 0, 905), items
    flags = {f for i in items for f in (i.get("water_reservation") or {}).get("flags", [])}
    assert "AQUIFER_SETTLEMENT_CORRECTION_REFUSED" in flags
    await run.meter((_ago(28), 125))
    await well.sweep()
    assert await _balance(well.ctx) == (60, 0, 875)


async def test_less_water_so_far_than_stated_corrects_nothing(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await _agronomist(well)
    await _states_it(well, run.req, **METERED)
    await run.meter((_ago(62), 0), (_ago(45), 40))
    items = await well.sweep()
    assert await run.booked() == [40.0]
    assert not any("correction" in (i.get("water_reservation") or {}) for i in items), items
    assert await well.flagged(run.req) == []


async def _two_measured(well, monkeypatch) -> SealedRun:
    """40 m3 and then 35 m3, with a meter reading in the soak between them."""
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await run.meter((_ago(62), 0), (_ago(45), 40), (_ago(28), 75))
    return run


async def test_a_run_holds_its_water_until_it_ended_and_settles_the_sum_once(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await _two_measured(well, monkeypatch)
    assert await run.sweep() is None, "a run in progress is nothing to report"
    assert await run.booked() == [35.0, 40.0], "each opening is in the balance at once"
    assert await well.sweep() == [], "nor is an opening of it, once it was measured"
    assert await well.states(run.req) == ["reserved", "reserved"]
    assert (await _balance(well.ctx))[0] == 0

    run.end()
    settled = await run.sweep()
    assert (settled["outcome"], settled["reasons"]) == ("settled", [])
    assert settled["water_reservation"]["status"] == "settled"
    assert Decimal(settled["water_reservation"]["proven_m3"]) == 75
    assert await _balance(well.ctx) == (75, 0, 925)
    assert await well.states(run.req) == ["released", "released"]
    assert await well.sweep() == []
    assert await _balance(well.ctx) == (75, 0, 925)


async def test_openings_the_balance_could_not_take_are_looked_at_once_each_later_on(
    well, monkeypatch
):
    """Two openings of one plan: each command belongs to its own record and to no other."""
    await _budget(well.ctx, "1000")
    await _person_posts(well, _today(), depletion_mm=60.0)
    run = await _two_measured(well, monkeypatch)
    await well.sweep()
    commands = sorted(opening["execution_request_id"] for opening in run.openings)
    items = await well.sweep(now=_ago(-10 * 24 * 60))
    looked = [i for i in items if "dispatch_authorization_id" not in i]  # the run has its own line
    assert sorted(i["command_id"] for i in looked) == commands


async def test_the_last_opening_and_the_run_are_settled_in_one_pass(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await _two_measured(well, monkeypatch)
    run.end()
    items = await well.sweep()
    assert [i["outcome"] for i in items] == ["settled"] * 3, items
    states = {i["water_reservation"]["status"] for i in items}
    assert states == {"held_run_in_progress", "settled"}
    assert await _balance(well.ctx) == (75, 0, 925)


async def test_a_run_nobody_ended_settles_once_its_window_has_closed(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)  # its window closes in an hour
    await run.opens(_ago(60))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    assert await run.sweep() is None
    assert await run.sweep(now=_ago(-60.5)) is None, "the clocks may still differ"
    assert (await run.sweep(now=_ago(-61.5)))["water_reservation"]["proven_m3"].startswith("40")
    assert await _balance(well.ctx) == (40, 0, 960)


async def test_an_opening_nothing_measured_keeps_the_whole_hold(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    run.end()
    for _ in range(2):
        item = await run.sweep()
        assert (item["outcome"], item["reasons"]) == ("held", ["OPENING_NOT_MEASURED#2"])
        assert item["water_reservation"]["reservation_held"] is True
    assert await run.booked() == [40.0]
    used, held, _left = await _balance(well.ctx)
    assert used == 0 and held >= 100, "what one opening used is not what the run used"
    await run.meter((_ago(28), 75))
    assert (await run.sweep())["outcome"] == "settled"
    assert await _balance(well.ctx) == (75, 0, 925)


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("delivery_state = 'expired', expired_at = now()", "OPENING_NOT_ANSWERED:expired#2"),
        ("ack_deadline = now() + interval '5 minutes'", "OPENING_WAITS_FOR_THE_DEVICE#2"),
        ("delivery_state = 'device_rejected', device_rejected_at = now()", None),
        # Only the actuator's own proof says a failed publish never reached the broker.
        ("delivery_state = 'publish_failed'", "OPENING_NOT_ANSWERED:publish_failed#2"),
        (
            "delivery_state = 'publish_failed', delivery_reason = 'something_else'",
            "OPENING_NOT_ANSWERED:publish_failed:something_else#2",
        ),
    ],
)
async def test_an_opening_the_device_did_not_confirm(well, monkeypatch, answer, why):
    """No answer may hide water; only a record that it never opened lets the first one settle."""
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    second = await run.opens(_ago(40), minutes=0, acked=False)
    async with well.admin.transaction():
        if "publish_failed" in answer:  # v238 lets no published command become this one
            await well.admin.execute("SET LOCAL session_replication_role = replica")
        await well.admin.execute(
            f"UPDATE device_commands_log SET {answer} WHERE command_id = $1", second
        )
    live = await run.sweep()
    unanswered = why is not None and why.startswith("OPENING_NOT_ANSWERED")
    assert (live and live["reasons"]) == ([why] if unanswered else None), "said while it runs"
    run.end()
    item = await run.sweep()
    if why is None:
        assert (item["outcome"], await _balance(well.ctx)) == ("settled", (40, 0, 960))
    else:
        assert (item["outcome"], item["reasons"]) == ("held", [why])
        assert await well.states(run.req) == ["reserved", "reserved"]


@pytest.mark.parametrize(
    ("second", "why"),
    [
        ({"state": "queued"}, None),
        ({"state": "delivering"}, "REQUEST_DELIVERING#2"),
        ({"state": "failed", "status": "failed", "nothing_sent": True, "age_s": 90}, None),
        (
            {"state": "failed", "status": "failed", "nothing_sent": True, "age_s": 5},
            "REQUEST_FAILED#2",
        ),
        (
            {"state": "failed", "status": "failed", "nothing_sent": False, "age_s": 90},
            "REQUEST_FAILED#2",
        ),
    ],
)
async def test_an_opening_the_actuator_never_recorded(well, monkeypatch, second, why):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    run.asked(**second)
    assert await run.sweep() is None
    run.end()
    item = await run.sweep()
    if why is None:
        assert (item["outcome"], await _balance(well.ctx)) == ("settled", (40, 0, 960))
    else:
        assert (item["outcome"], item["reasons"]) == ("held", [why])


async def test_a_refused_opening_does_not_free_the_water_of_a_live_run(well, monkeypatch):
    """The next opening relies on the same hold and never makes another one."""
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    first = await run.opens(_ago(60), minutes=0, acked=False)
    await well.admin.execute(
        "UPDATE device_commands_log SET delivery_state = 'device_rejected',"
        " device_rejected_at = now() WHERE command_id = $1",
        first,
    )
    await run.sweep()
    assert await well.states(run.req) == ["reserved", "reserved"]
    await run.opens(_ago(40))
    await run.meter((_ago(42), 0), (_ago(28), 35))
    run.end()
    assert (await run.sweep())["outcome"] == "settled"
    assert await _balance(well.ctx) == (35, 0, 965)


async def test_an_opening_that_seems_empty_is_not_hidden_in_the_sum(well, monkeypatch):
    """The valve opened and only flow samples say zero: as for a run of one, that proves nothing."""
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    for step in range(11):
        await well.reading("water_flow_rate", 0.0, "m3/h", _ago(40 - step))
    run.end()
    item = await run.sweep()
    assert (item["outcome"], item["reasons"]) == ("held", ["OPENING_ZERO_NOT_PROVEN#2"])
    assert not await well.admin.fetchval(
        "SELECT count(*) FROM events WHERE tenant_id = $1::uuid"
        " AND event_type = 'irrigation.execution.completed'",
        well.tenant,
    ), "nor is it told to the learning loop as a run that delivered less"
    assert await well.states(run.req) == ["reserved", "reserved"]
    assert (await _balance(well.ctx))[0] == 0


async def test_an_empty_opening_proven_by_the_meter_settles(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await run.meter((_ago(62), 0), (_ago(45), 40), (_ago(28), 40))
    run.end()
    assert (await run.sweep())["outcome"] == "settled"
    assert await _balance(well.ctx) == (40, 0, 960)


async def test_a_run_that_ended_before_anything_opened_gives_all_its_water_back(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    run.asked("queued")
    assert await run.sweep() is None
    assert await well.states(run.req) == ["reserved", "reserved"]
    run.end("emergency_stop")
    item = await run.sweep()
    assert item["water_reservation"]["status"] == "released_never_ran"
    assert await well.states(run.req) == ["cancelled", "cancelled"]
    assert await _balance(well.ctx) == (0, 0, 1000)


async def test_a_better_reading_of_one_opening_after_the_run_was_settled(well, monkeypatch):
    """v298 settles once: the run's new total is kept beside it, and counts on the aquifer."""
    await _budget(well.ctx, "1000")
    run = await SealedRun.start(well, monkeypatch)
    await run.opens(_ago(60))
    await run.opens(_ago(40))
    await run.meter((_ago(62), 0), (_ago(45), 40))
    for step in range(11):  # the second opening had a flow sensor only: 30 m3/h for 10 minutes
        await well.reading("water_flow_rate", 30.0, "m3/h", _ago(40 - step))
    run.end()
    water = (await run.sweep())["water_reservation"]
    first = Decimal(water["proven_m3"])
    assert 44 < first < 46 and water["quality"] == "derived_flow_time", water

    await run.meter((_ago(28), 100))  # 60 m3 passed in the second opening
    items = await well.sweep()
    water = items[-1]["water_reservation"]
    assert (water["status"], water["correction"]["later_m3"]) == ("replayed", "100.0"), items
    assert "AQUIFER_SETTLEMENT_CORRECTION_REFUSED" in water["flags"]
    from api.irrigation_automatic_reservation import unbooked_automatic_use_m3

    unbooked = await unbooked_automatic_use_m3(
        well.admin,
        tenant_id=well.tenant,
        shared_resource_id=water["shared_resource_id"],
        period_start=_ago(3 * 24 * 60),
        period_end=_ago(-24 * 60),
    )
    assert unbooked == 100 - first
    await run.meter((_ago(29), 90))  # one nearer to the close, received later: the last one speaks
    water = (await well.sweep())[-1]["water_reservation"]
    assert water["correction"]["later_m3"] == "90.0"


async def test_an_opening_is_booked_with_its_share_of_the_signed_volume(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await _two_measured(well, monkeypatch)
    await run.sweep()
    rows = await well.admin.fetch(
        "SELECT run_opening, planned_volume_m3::float AS m3, planned_depth_mm::float AS mm"
        " FROM as_applied_irrigation_runs WHERE execution_plan_id = $1 ORDER BY run_opening",
        run.req["plan_id"],
    )
    assert [tuple(r) for r in rows] == [(1, 40.0, 2.0), (2, 40.0, 2.0)]


async def test_a_run_whose_owner_is_silent_keeps_its_water(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await _two_measured(well, monkeypatch)
    await run.sweep()
    run.end()

    async def down(plan_id, *, tenant_id):
        raise well.rt._Unsettleable("PLAN_STATE_UNAVAILABLE:503")

    with monkeypatch.context() as patch:
        patch.setattr(well.rt, "_read_plan_state", down)
        assert await run.sweep() is None
        late = await run.sweep(now=_ago(-120))
        assert late["reasons"] == ["RUN_NOT_SETTLED"]
    assert (await _balance(well.ctx))[0] == 0
    assert (await run.sweep())["outcome"] == "settled"


async def test_a_refused_settlement_of_a_run_is_named_and_keeps_the_water(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await _two_measured(well, monkeypatch)
    run.end()

    async def refused(_conn, **_kw):
        return {"status": "settlement_refused", "reservation_held": True, "flags": []}

    with monkeypatch.context() as patch:
        patch.setattr("api.irrigation_automatic_reservation.settle_automatic_irrigation", refused)
        item = await run.sweep()
    assert (item["outcome"], item["reasons"]) == ("held", ["SETTLEMENT_REFUSED"])
    assert await well.states(run.req) == ["reserved", "reserved"]
    assert (await run.sweep())["outcome"] == "settled"


async def test_the_state_of_another_authorization_settles_nothing(well, monkeypatch):
    await _budget(well.ctx, "1000")
    run = await _two_measured(well, monkeypatch)
    await run.sweep()
    run.end()
    read = well.rt._read_plan_state

    async def another(plan_id, *, tenant_id):
        return await read(plan_id, tenant_id=tenant_id) | {"dispatch_authorization_id": "other"}

    monkeypatch.setattr(well.rt, "_read_plan_state", another)
    item = await run.sweep()
    assert (item["outcome"], item["reasons"]) == ("held", ["RUN_STATE_IS_NOT_THIS_RESERVATIONS"])
    assert await well.states(run.req) == ["reserved", "reserved"]


# ── the runner (ADR-0060): the same run, asked for, opened, measured and ended by itself ────
class RunnerRun:
    """A sealed run in the real decision-service, taken from opening to opening by the runner.

    The plan is planted as sealing stores it (its own tests hold that). From there on everything
    is the owners' own: the platform's route starts the run, the actuator claims, publishes and
    answers, the runner measures and asks for the next. Times are moved into the past instead of
    waited for, and no valve is moved.
    """

    COUNT, SECONDS, SOAK, VOLUME = 2, 600, 900, 80.0

    def __init__(self, well):
        self.well, tag = well, uuid.uuid4().hex
        self.plan_id, self.authorization = f"p-{tag}", f"a-{tag}"
        self.req = {"plan_id": self.plan_id, "authorization_id": self.authorization}

    @classmethod
    async def sealed(cls, well, monkeypatch):
        ends, decided = _ago(-60), _ago(120)
        from api import scheduler

        for flag in (automatic_run.FLAG, automatic_run.RUNNER_FLAG):
            monkeypatch.setenv(flag, "1")
        named = scheduler.list_sweep_tenant_ids

        async def ours(pool, *, sweep):  # a shared database keeps other tests' tenants
            return sorted({well.tenant, well.other} & set(await named(pool, sweep=sweep)))

        monkeypatch.setattr(scheduler, "list_sweep_tenant_ids", ours)
        run = cls(well)
        area = await well.admin.fetchval(
            "SELECT area_ha::float8 FROM fields WHERE field_id = $1", well.field_id
        )
        terms = {
            "schema_version": automatic_run.SCHEMA_VERSION,
            "tenant_id": well.tenant,
            "field_id": well.field_id,
            "season_id": well.season_id,
            "valid_from": (decided + MIN).isoformat(),
            "valid_until": ends.isoformat(),
            "opening_count": cls.COUNT,
            "opening_duration_sec": cls.SECONDS,
            "soak_sec": cls.SOAK,
            "actuator_device_id": well.actuator,
            "planned_volume_m3": cls.VOLUME,
            "target_volume_m3": cls.VOLUME,
            # decision-service signs no run without it: what the valve passes while it is open.
            "proven_flow_m3_h": cls.VOLUME * 3600 / (cls.COUNT * cls.SECONDS),
            "irrigated_area_ha": area,
        }
        digest = uuid.uuid4().hex * 2
        for sql, *args in (
            (
                "INSERT INTO decision_record (decision_id, tenant_id, decision_type, stage, field_id,"
                " decision_value, review_state, candidate_lineage_id, created_at,"
                " decision_value_digest) VALUES ($1, $2::uuid, 'irrigation', 'candidate', $3,"
                " $4::jsonb, 'approved', $1, $5, $6)",
                well.field_id,
                json.dumps({"season_id": well.season_id, "requested_mm": 4.0}),
                decided,
                digest,
            ),
            (
                "INSERT INTO decision_reviews (review_id, decision_id, tenant_id, action,"
                " previous_state, new_state, reason, reviewed_by, candidate_lineage_id,"
                " idempotency_key, request_hash, policy_version) VALUES ($1, $1, $2::uuid,"
                " 'approve', 'pending_approval', 'approved', 'ok', 'r', $1, $1, $1, 'p1')",
            ),
            (
                "INSERT INTO decision_execution_plans (execution_plan_id, tenant_id, decision_id,"
                " review_id, candidate_lineage_id, operation_type, status, idempotency_key,"
                " request_hash, created_by, target_zone_ids, required_resources, constraints,"
                " planned_start, planned_end, decision_value_digest) VALUES ($1, $2::uuid, $1, $1,"
                " $1, 'automatic_irrigation', 'planned', $1, $1, 'p', $3::jsonb, $4::jsonb,"
                " $5::jsonb, $6, $7, $8)",
                "[]",
                json.dumps([{"type": "irrigation_device", "device_id": well.actuator}]),
                json.dumps(terms),
                decided + MIN,
                ends,
                digest,
            ),
            (
                "INSERT INTO decision_dispatch_authorizations (dispatch_authorization_id, tenant_id,"
                " execution_plan_id, decision_id, review_id, candidate_lineage_id,"
                " expected_plan_state, status, policy_version, weather_snapshot_id,"
                " resource_snapshot_id, authorization_reason, idempotency_key, request_hash,"
                " authorized_by) VALUES ($3, $2::uuid, $1, $1, $1, $1, 'planned', 'authorized',"
                " 'p1', 'w1', 'r1', 'ok', $3, $3, 'm')",
                run.authorization,
            ),
        ):
            await run.decision(sql, run.plan_id, well.tenant, *args)
        return run

    async def decision(self, sql, *args, fetch=None):
        conn = await asyncpg.connect(self.well.decision_dsn)
        try:
            if fetch:
                return await getattr(conn, fetch)(sql, *args)
            async with conn.transaction():
                await conn.execute("SET LOCAL session_replication_role = replica")
                return await conn.execute(sql, *args)
        finally:
            await conn.close()

    async def start(self, **inner):
        """What the person who starts it sends: an opening without a number."""
        body = {
            "dispatch_authorization_id": self.authorization,
            "execution_plan_id": self.plan_id,
            "decision_id": self.plan_id,
            "target_type": "equipment",
            "target_id": self.well.actuator,
            "operation_type": automatic_run.OPERATION,
            "command_payload": {
                "device_id": self.well.actuator,
                "command": "open",
                "field_id": self.well.field_id,
                "payload": {
                    "execution_plan_id": self.plan_id,
                    "duration_sec": self.SECONDS,
                    **inner,
                },
            },
            "idempotency_key": f"x-{self.authorization}",
        }
        path = f"/v1/dispatch-authorizations/{self.authorization}/execute"
        return await self.well._post(path, body, self.well.tenant)

    async def opens(self, at, *, m3=None, minutes=10, before=2, after=5):
        """The opening waiting at decision-service: sent, confirmed at ``at``, closed, metered."""
        asked = (await self.openings())[-1]
        assert asked["state"] == "queued", asked
        assert await self.well.dispatch() == 1
        await self.well.device_ack(
            {
                "tenant": self.well.tenant,
                "device": self.well.actuator,
                "command_id": asked["execution_request_id"],
            },
            at,
        )
        await self.decision(
            "UPDATE decision_execution_delivery_attempts SET claimed_at = $2"
            " WHERE execution_request_id = $1",
            asked["execution_request_id"],
            at - MIN / 30,
        )
        if minutes:
            closing = SimpleNamespace(
                tenant_id=self.well.tenant, execution_plan_id=self.plan_id, run_opening=None
            )
            await self.well.command(closing, "close", at + minutes * MIN)
        if m3 is not None:
            await self.well.reading("water_meter_total", self.total, "m3", at - before * MIN)
            self.total += m3
            await self.well.reading(
                "water_meter_total", self.total, "m3", at + (minutes + after) * MIN
            )
        return asked["execution_request_id"]

    total = 1000.0

    async def booked(self):
        return sorted(b["m3"] for b in await self.well.booked(self.req))

    async def openings(self) -> list[dict]:
        run = (await self.state())["automatic_run"]
        return run["openings"] if run else []

    async def state(self):
        return await self.well.rt._read_plan_state(self.plan_id, tenant_id=self.well.tenant)

    async def ended(self) -> tuple:
        run = (await self.state())["automatic_run"]
        return run["end_reason"], run["ended_by"]

    async def passes(self, now=None) -> dict[str, int]:
        """One scheduled pass over this test's tenants; what it did, without the zeros."""
        counts = await self.well.rt.run_live_automatic_runs(self.well.jobs_pool, now=now)
        return {name: number for name, number in counts.items() if number}

    async def closes(self) -> list[str]:
        rows = await self.decision(
            "SELECT requested_by FROM decision_execution_requests WHERE run_opening IS NULL"
            " AND dispatch_authorization_id = $1",
            self.authorization,
            fetch="fetch",
        )
        return [row["requested_by"] for row in rows]

    async def alerts(self) -> list[tuple]:
        rows = await self.well.admin.fetch(
            "SELECT a.severity, a.message_ar, (SELECT count(*) FROM events e"
            " WHERE e.entity_id = a.alert_id AND e.event_type = 'alert.created') AS told"
            " FROM alerts a WHERE a.tenant_id = $1::uuid AND a.field_id = $2",
            self.well.tenant,
            self.well.field_id,
        )
        return [(row["severity"], row["message_ar"], row["told"]) for row in rows]


@pytest.fixture
async def sealed_run(well, monkeypatch):
    await _budget(well.ctx, "1000")
    return await RunnerRun.sealed(well, monkeypatch)


async def test_the_runner_takes_a_run_from_its_first_opening_to_its_settlement(sealed_run, well):
    run = sealed_run
    await run.start()
    assert await well.states(run.req) == ["reserved", "reserved"], "the whole run, once"
    assert [o["run_opening"] for o in await run.openings()] == [1]
    assert await run.passes() == {"waiting": 1}

    await run.opens(_ago(60), m3=41)
    assert await run.passes(now=_ago(45)) == {"waiting": 1}, "the meter's last reading"
    assert await run.booked() == []
    assert await run.passes(now=_ago(37)) == {"waiting": 1}, "measured; the soil still soaks"
    assert await run.booked() == [41.0]
    assert len(await run.openings()) == 1
    assert await run.passes() == {"opening_asked": 1}
    second = (await run.openings())[1]
    assert (second["run_opening"], second["state"]) == (2, "queued")
    assert second["command_payload"]["payload"]["duration_sec"] == run.SECONDS
    assert await run.passes() == {"waiting": 1}

    await run.opens(_ago(30), m3=38)
    assert await run.ended() == (None, None)
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("completed", "system-scheduler")
    assert await run.booked() == [38.0, 41.0]
    assert await run.passes() == {}, "an ended run is on nobody's list"
    assert (await run.closes(), await run.alerts()) == ([], [])
    await well.sweep()
    assert await well.states(run.req) == ["released", "released"]
    assert await _balance(well.ctx) == (79, 0, 921)


async def _completions(run) -> list[dict]:
    from api.event_bus import outbox_envelope

    rows = await run.well.admin.fetch(
        "SELECT e.*, o.nats_subject FROM events e JOIN event_outbox o USING (event_id)"
        " WHERE e.tenant_id = $1::uuid AND e.event_type = 'irrigation.execution.completed'"
        " AND e.entity_id = $2",
        run.well.tenant,
        run.plan_id,
    )
    return [outbox_envelope(row) for row in rows]


async def _learned(run, *envelopes) -> list[dict]:
    """The worker's answers, and then what it kept."""
    from workers.canonical_execution_learning_worker import handle_envelope

    answers = [await handle_envelope(run.well.app_pool, envelope) for envelope in envelopes]
    kept = await run.well.admin.fetch(
        "SELECT payload FROM irrigation_outcome_evidence WHERE execution_plan_id = $1", run.plan_id
    )
    return [a["status"] for a in answers], [json.loads(row["payload"]) for row in kept]


async def test_a_finished_run_is_learned_from_once_and_as_a_whole(sealed_run, well):
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=41)
    await well.sweep()
    assert await _completions(run) == [], "nothing is missing, but the run is not over"
    assert await run.passes() == {"opening_asked": 1}
    await well.sweep()
    assert await _completions(run) == [], "one opening is not the irrigation"
    await run.opens(_ago(30), m3=38)
    assert await run.passes() == {"ended": 1}
    await asyncio.gather(*(well.sweep() for _ in range(2)))
    await well.sweep()
    (event,) = await _completions(run)
    assert {k: v for k, v in event["payload"].items() if k != "ledger_event_digest"} == {
        "source": "automatic_run",
        "openings": 2,
        "signed_openings": 2,
        "end_reason": "completed",
    }
    assert event["entity_type"] == "irrigation_execution_plan"
    statuses, (kept,) = await _learned(run, event, event)
    assert statuses == ["completed", "replayed"]
    assert (kept["applied_volume_m3"], kept["volume_quality"]) == (79.0, "measured_meter")
    assert kept["planned_depth_mm"] == pytest.approx(4)  # 80 m3 on 2 ha
    assert kept["actual_depth_mm"] == pytest.approx(3.95)
    assert kept["reason_codes"] == ["NO_INDEPENDENT_POST_IRRIGATION_MEASUREMENT"]
    closed = await well.admin.fetch(
        "SELECT verified, learning_eligible FROM irrigation_closed_loop_records"
        " WHERE execution_plan_id = $1",
        run.plan_id,
    )
    assert [tuple(row) for row in closed] == [(True, False)]
    ended = await well.admin.fetch(
        "SELECT t.actual_end_at FROM canonical_as_applied_irrigation_truths t"
        " JOIN as_applied_irrigation_runs r ON r.id = t.run_id WHERE r.execution_plan_id = $1",
        run.plan_id,
    )
    occurred = await well.admin.fetchval(
        "SELECT occurred_at FROM events WHERE event_id = $1::uuid", event["event_id"]
    )
    assert occurred == max(row["actual_end_at"] for row in ended), "when it ended, not when told"


async def _booked_but_untold(run, well) -> None:
    """A stopped run whose one opening is booked and of which nobody was told yet."""
    await run.start()
    await run.opens(_ago(60), m3=40)
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(well.rt, "_report_finished_runs", _nothing)
        await well.sweep()
    assert await _completions(run) == []


_STORED = {
    # what is changed in the database once the run was told: (sql, change of the message, answer)
    "a_key_more": (
        "UPDATE events SET payload = payload || '{\"note\": 1}' WHERE event_id = $1::uuid",
        {"note": 1},
        "AUTOMATIC_COMPLETION_POINTER_REQUIRED",
    ),
    "not_the_systems": (
        "UPDATE events SET source = 'web' WHERE event_id = $1::uuid",
        {},
        "AUTOMATIC_COMPLETION_NOT_VISIBLE",
    ),
    "other_bookings": (
        "UPDATE events SET payload = payload || jsonb_build_object('ledger_event_digest',"
        " repeat('0', 64)) WHERE event_id = $1::uuid",
        {"ledger_event_digest": "0" * 64},
        "AUTOMATIC_COMPLETION_POINTER_MISMATCH",
    ),
    "another_plan": (
        "UPDATE as_applied_irrigation_runs r SET plan_digest = repeat('0', 64) FROM events e"
        " WHERE e.event_id = $1::uuid AND r.execution_plan_id = e.entity_id",
        {},
        "AUTOMATIC_COMPLETION_PLAN_MISMATCH",
    ),
    "another_depth": (
        "UPDATE irrigation_water_ledger_reconciliations w SET applied_depth_mm = 1 FROM events e"
        " WHERE e.event_id = $1::uuid AND w.execution_plan_id = e.entity_id",
        {},
        "AUTOMATIC_COMPLETION_POINTER_MISMATCH",
    ),
}


@pytest.mark.parametrize("changed", _STORED)
async def test_a_sealed_run_whose_records_disagree_is_not_learned_from(sealed_run, well, changed):
    from workers.canonical_execution_learning_worker import handle_envelope

    sql, message, answer = _STORED[changed]
    run = sealed_run
    await _booked_but_untold(run, well)
    await well.sweep()
    (event,) = await _completions(run)
    async with well.admin.transaction():
        await well.admin.execute("SET LOCAL session_replication_role = replica")
        assert await well.admin.execute(sql, event["event_id"]) == "UPDATE 1"
    event = {**event, "payload": event["payload"] | message}
    if answer.endswith("NOT_VISIBLE"):
        said = await handle_envelope(well.app_pool, event)
        assert said == {"status": "blocked", "reason": answer}
    else:
        with pytest.raises(ValueError, match=answer):
            await handle_envelope(well.app_pool, event)
    assert not await well.admin.fetchval(
        "SELECT count(*) FROM irrigation_outcome_evidence WHERE execution_plan_id = $1", run.plan_id
    )


async def test_a_run_its_window_ended_is_not_called_completed(sealed_run, well):
    """Nobody ended it: its last hour passed. That is said, and the openings that ran count."""
    from api.platform_runtime import tenant_connection

    run = sealed_run
    await _booked_but_untold(run, well)
    state = await run.state()
    state["automatic_run"] = {**state["automatic_run"], "end_reason": None}
    async with tenant_connection(well._user()) as conn:
        assert await well.rt._emit_run_completion(
            conn,
            tenant_id=well.tenant,
            plan_id=run.plan_id,
            state=state,
            now=dt.datetime.now(dt.UTC) + dt.timedelta(days=2),
        )
    (event,) = await _completions(run)
    assert event["payload"]["end_reason"] == "window_over"


async def test_openings_of_an_earlier_approval_are_not_the_plans_run(sealed_run, well, monkeypatch):
    run = sealed_run
    await _booked_but_untold(run, well)
    state, asked = await run.state(), []

    async def emit(_conn, *, plan_id, **_):
        asked.append(plan_id)

    monkeypatch.setattr(well.rt, "_emit_run_completion", emit)
    for authorization, reported in (("a-later-approval", []), (run.authorization, [run.plan_id])):
        answer = {**state, "dispatch_authorization_id": authorization}
        monkeypatch.setattr(well.rt, "_plan_state_in_pass", _answers(answer))
        await well.rt._report_finished_runs(
            well._user(), current=well.rt._Pass(), now=dt.datetime.now(dt.UTC)
        )
        assert asked == reported


@pytest.mark.parametrize("refused", [False, True])
async def test_a_run_that_cannot_be_reported_does_not_stop_the_next(
    sealed_run, well, monkeypatch, refused
):
    run = sealed_run
    await _booked_but_untold(run, well)
    read, asked = well.rt._plan_state_in_pass, []

    async def state(current, plan_id, *, tenant_id):
        asked.append(plan_id)
        if plan_id == "unreadable":
            if refused:
                raise well.rt._Unsettleable("PLAN_STATE_UNAVAILABLE:404")
            raise RuntimeError("its records cannot be read")
        return await read(current, plan_id, tenant_id=tenant_id)

    monkeypatch.setattr(well.rt, "_plan_state_in_pass", state)
    monkeypatch.setattr(
        well.rt,
        "_UNREPORTED_RUNS_SQL",
        "SELECT 'unreadable' AS execution_plan_id, 'none' AS authorization_id"
        f" UNION ALL SELECT * FROM ({well.rt._UNREPORTED_RUNS_SQL}) q",
    )
    await well.rt._report_finished_runs(
        well._user(), current=well.rt._Pass(), now=dt.datetime.now(dt.UTC)
    )
    assert asked == ["unreadable", run.plan_id]
    assert len(await _completions(run)) == 1


@pytest.mark.parametrize("why", ["out_of_time", "owner_down"])
async def test_a_pass_that_is_over_reports_no_more_runs(sealed_run, well, why):
    run = sealed_run
    await _booked_but_untold(run, well)
    current = well.rt._Pass()
    if why == "out_of_time":
        current.deadline = 0
    else:
        current.owner_down = "decision_service_unavailable"
    now = dt.datetime.now(dt.UTC)
    await well.rt._report_finished_runs(well._user(), current=current, now=now)
    assert await _completions(run) == []
    await well.rt._report_finished_runs(well._user(), current=well.rt._Pass(), now=now)
    assert len(await _completions(run)) == 1


async def _balance_before(well, depletion_mm) -> None:
    """The daily worker's own row of the day before, so that a booking has a balance to change."""
    from api.water_ledger_auto import AUTO_CREATED_BY

    await well.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", well.field_id)
    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, created_by,"
        " decision, created_at) VALUES ($1::uuid, $2, $3, $4, $5, 'auto:daily_balance',"
        " now() - interval '1 day')",
        well.tenant,
        well.field_id,
        _today() - dt.timedelta(days=2),
        depletion_mm,
        AUTO_CREATED_BY,
    )


async def _booked_mm(well) -> list[float]:
    rows = await well.admin.fetch(
        "SELECT (payload ->> 'infiltrated_depth_mm')::float8 AS mm"
        " FROM irrigation_water_ledger_reconciliations"
        " WHERE field_id = $1 AND status = 'reconciled'",
        well.field_id,
    )
    return [row["mm"] for row in rows]


async def test_the_balance_after_a_run_holds_the_water_of_every_opening(sealed_run, well):
    run = sealed_run
    await _balance_before(well, 20.0)
    await run.start()
    await run.opens(_ago(60), m3=41)
    assert await run.passes() == {"opening_asked": 1}
    await run.opens(_ago(30), m3=38)
    assert await run.passes() == {"ended": 1}
    await well.sweep()
    (event,) = await _completions(run)
    _, (kept,) = await _learned(run, event)
    first, second = await _booked_mm(well)
    assert min(first, second) > 1
    assert kept["depletion_before_mm"] == pytest.approx(20.0)
    assert kept["depletion_after_mm"] == pytest.approx(20.0 - first - second)


async def test_what_a_stopped_run_did_not_deliver_is_not_blamed_on_the_valve(sealed_run, well):
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    await well.sweep()
    (event,) = await _completions(run)
    assert (event["payload"]["openings"], event["payload"]["signed_openings"]) == (1, 2)
    statuses, (kept,) = await _learned(run, event)
    assert statuses == ["completed"]
    assert (kept["planned_depth_mm"], kept["actual_depth_mm"]) == (4.0, 2.0)
    assert "RUN_ENDED_EARLY:field_rained_since" in kept["reason_codes"]


async def test_a_run_is_not_learned_from_until_all_its_water_is_measured(sealed_run, well):
    from api.platform_runtime import tenant_connection

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=41)
    assert await run.passes() == {"opening_asked": 1}
    second = _ago(30)
    await run.opens(second)
    assert await run.passes() == {"ended": 1}
    assert (await run.ended())[0] == "opening_not_measured"
    await well.sweep()
    assert await _completions(run) == []
    async with tenant_connection(well._user()) as conn:  # nor by whoever asks for it by name
        said = {"plan_id": run.plan_id, "tenant_id": well.tenant, "state": await run.state()}
        assert not await well.rt._emit_run_completion(conn, **said, now=dt.datetime.now(dt.UTC))
    await well.metered(second - 2 * MIN, second + 15 * MIN, 39)  # the meter was off the network
    for _ in range(2):
        await well.sweep()
    (event,) = await _completions(run)
    assert event["payload"]["openings"] == 2
    _, (kept,) = await _learned(run, event)
    assert kept["applied_volume_m3"] == 80.0
    assert "RUN_ENDED_EARLY:opening_not_measured" in kept["reason_codes"]


async def test_a_run_that_opened_nothing_teaches_nothing(sealed_run, well):
    run = sealed_run
    await run.start()
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    await well.sweep()
    assert await _completions(run) == []
    # The sweep does not list such a run. Asked by name, the answer is no, not an error.
    import api.irrigation_automatic_reservation as reservation
    from api.platform_runtime import tenant_connection

    said = {"plan_id": run.plan_id, "tenant_id": well.tenant, "state": await run.state()}
    said["now"] = dt.datetime.now(dt.UTC)
    async with tenant_connection(well._user()) as conn:
        over, openings, _ = await reservation.openings_of_run(conn, **said)
        assert over and set(openings.values()) == {reservation.NEVER_OPENED}
        assert await well.rt._emit_run_completion(conn, **said) is False


async def test_the_completion_of_a_run_only_points_to_its_bookings(sealed_run, well):
    from workers.canonical_execution_learning_worker import handle_envelope

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    await well.sweep()
    (event,) = await _completions(run)
    for change in (
        {"openings": 2},
        {"signed_openings": 9},
        {"end_reason": "completed"},
        {"ledger_event_digest": "0" * 64},
        {"applied_volume_m3": 500},
    ):
        forged = {**event, "payload": event["payload"] | change}
        with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_POINTER"):
            await handle_envelope(well.app_pool, forged)
    unseen = await handle_envelope(well.app_pool, {**event, "event_id": str(uuid.uuid4())})
    assert unseen == {"status": "blocked", "reason": "AUTOMATIC_COMPLETION_NOT_VISIBLE"}
    # Nor may one opening be closed as if it were the run.
    opening = await well.admin.fetchval(
        "SELECT id::text FROM as_applied_irrigation_runs WHERE execution_plan_id = $1", run.plan_id
    )
    from api.platform_runtime import tenant_connection

    async with tenant_connection(well._user()) as conn:
        alone = await well.rt.finalize_irrigation_closed_loop(
            conn,
            run_id=opening,
            measured_at=dt.datetime.now(dt.UTC),
            expected_depletion_after_mm=None,
            source_digests={},
        )
    assert alone == {"status": "blocked", "reason": "SEALED_RUN_IS_CLOSED_AS_A_WHOLE"}
    assert (await _learned(run, event))[0] == ["completed"]


async def test_a_run_is_reported_only_with_the_bookings_of_its_own_openings(sealed_run, well):
    """As many bookings as openings that ran is not enough: they must be the same ones."""
    import api.irrigation_automatic_reservation as reservation
    from api.platform_runtime import tenant_connection

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(well.rt, "_report_finished_runs", _nothing)
        await well.sweep()  # books the opening
    said = {"plan_id": run.plan_id, "tenant_id": well.tenant, "state": await run.state()}
    said["now"] = dt.datetime.now(dt.UTC)
    async with tenant_connection(well._user()) as conn:
        _, known, _ = await reservation.openings_of_run(conn, **said)
        ((number, booked),) = [
            item for item in known.items() if item[1] == reservation.OPENING_BOOKED
        ]
        never = reservation.NEVER_OPENED
        for wrong in ({number: never, type(number)(9): booked}, {number: never}, {"?": booked}):
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(reservation, "openings_of_run", _answers((True, wrong, [])))
                assert await well.rt._emit_run_completion(conn, **said) is False
        # "completed" with an opening missing contradicts itself: its event would only be refused.
        signed = said["state"]["automatic_run"]
        claimed = {**signed, "end_reason": "completed", "opening_count": 2}
        said["state"] = {**said["state"], "automatic_run": claimed}
        with pytest.raises(well.rt._Unsettleable, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
            await well.rt._emit_run_completion(conn, **said)
    assert await _completions(run) == []
    await well.sweep()
    assert len(await _completions(run)) == 1


async def test_a_run_with_an_opening_nobody_signed_is_not_reported(sealed_run, well):
    """No path of the product stores such a number, so the record is changed past its own guards:
    both readings then agree on it, and the run's one event must still not be spent."""
    import api.irrigation_automatic_reservation as reservation
    from api.platform_runtime import tenant_connection

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    assert await run.passes() == {"opening_asked": 1}
    await run.opens(_ago(30), m3=39)
    assert await run.passes() == {"ended": 1}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(well.rt, "_report_finished_runs", _nothing)
        await well.sweep()  # books both openings
    said = {"plan_id": run.plan_id, "tenant_id": well.tenant, "state": await run.state()}
    said["now"] = dt.datetime.now(dt.UTC)
    assert said["state"]["automatic_run"]["opening_count"] == 2

    async def number(old, new):
        async with well.admin.transaction():
            await well.admin.execute("SET LOCAL session_replication_role = replica")
            assert await well.admin.fetchval(
                "UPDATE as_applied_irrigation_runs SET run_opening = $3"
                " WHERE execution_plan_id = $1 AND run_opening = $2 RETURNING run_opening",
                run.plan_id,
                old,
                new,
            )

    await number(2, 3)
    booked = dict.fromkeys(("1", "3"), reservation.OPENING_BOOKED)
    async with tenant_connection(well._user()) as conn:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reservation, "openings_of_run", _answers((True, booked, [])))
            for end in ("completed", "field_rained_since"):
                signed = said["state"]["automatic_run"] | {"end_reason": end}
                state = said["state"] | {"automatic_run": signed}
                with pytest.raises(well.rt._Unsettleable, match="EVIDENCE_MISMATCH"):
                    await well.rt._emit_run_completion(conn, **said | {"state": state})
    assert await _completions(run) == []
    await number(3, 2)
    await well.sweep()
    (event,) = await _completions(run)
    assert event["payload"]["openings"] == 2


async def test_a_run_is_not_reported_with_water_booked_under_another_approval(sealed_run, well):
    """A plan has one authorization for good, so the record is changed past its own guards. The
    owner's reading then misses that opening; were it to list it all the same, the run's one event
    must still not be spent."""
    import api.irrigation_automatic_reservation as reservation
    from api.platform_runtime import tenant_connection

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    assert await run.passes() == {"opening_asked": 1}
    await run.opens(_ago(30), m3=39)
    assert await run.passes() == {"ended": 1}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(well.rt, "_report_finished_runs", _nothing)
        await well.sweep()  # books both openings
    said = {"plan_id": run.plan_id, "tenant_id": well.tenant, "state": await run.state()}
    said["now"] = dt.datetime.now(dt.UTC)
    current = said["state"]["dispatch_authorization_id"]
    listed = _answers((True, dict.fromkeys(("1", "2"), reservation.OPENING_BOOKED), []))

    async def book_under(authorization_id, *numbers):
        async with well.admin.transaction():
            await well.admin.execute("SET LOCAL session_replication_role = replica")
            changed = await well.admin.execute(
                "UPDATE as_applied_irrigation_runs SET authorization_id = $3"
                " WHERE execution_plan_id = $1 AND run_opening = ANY($2::int[])",
                run.plan_id,
                list(numbers),
                authorization_id,
            )
        assert changed == f"UPDATE {len(numbers)}"

    async def refused(**state):
        for end in ("completed", "field_rained_since"):
            signed = said["state"]["automatic_run"] | {"end_reason": end}
            changed = said["state"] | {"automatic_run": signed} | state
            async with tenant_connection(well._user()) as conn:
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(reservation, "openings_of_run", listed)
                    with pytest.raises(well.rt._Unsettleable, match="EVIDENCE_MISMATCH"):
                        await well.rt._emit_run_completion(conn, **said | {"state": changed})

    for others in ((2,), (1,), (1, 2)):
        await book_under("an-older-approval", *others)
        async with tenant_connection(well._user()) as conn:
            assert await well.rt._emit_run_completion(conn, **said) is False
        await refused()
        await book_under(current, *others)
    for unknown in (None, ""):  # the column takes no NULL, but the owner's answer might
        await refused(dispatch_authorization_id=unknown)
    assert await _completions(run) == []
    await well.sweep()
    (event,) = await _completions(run)
    assert (event["payload"]["openings"], event["payload"]["end_reason"]) == (2, "completed")


async def test_two_passes_at_once_report_a_run_once(sealed_run, well):
    from api.platform_runtime import tenant_connection

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(well.rt, "_report_finished_runs", _nothing)
        await well.sweep()  # books the opening
    said = {"plan_id": run.plan_id, "tenant_id": well.tenant, "state": await run.state()}
    said["now"] = dt.datetime.now(dt.UTC)

    async def report():
        async with tenant_connection(well._user()) as conn:
            return await well.rt._emit_run_completion(conn, **said)

    async with tenant_connection(well._user()) as conn:
        assert await well.rt._emit_run_completion(conn, **said) is True
        first = await conn.fetchval("SELECT pg_backend_pid()")
        second = asyncio.create_task(report())
        for _ in range(100):
            if await well.admin.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE NOT l.granted"
                " AND $1 = ANY(pg_blocking_pids(l.pid)))",
                first,
            ):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the second pass did not wait for the first")
    assert await second is False
    assert len(await _completions(run)) == 1


def _answers(what):
    async def answer(*_args, **_kwargs):
        return what

    return answer


async def _nothing(*_a, **_k):
    return None


async def test_a_run_waits_for_decision_service_and_is_then_reported(sealed_run, well, monkeypatch):
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await _gauge_rained(well, run)
    assert await run.passes() == {"ended": 1}
    with monkeypatch.context() as patch:

        async def down(*_a, **_k):
            raise well.rt._Unsettleable("DECISION_SERVICE_UNAVAILABLE:503")

        patch.setattr(well.rt, "_read_plan_state", down)
        await well.sweep()
    assert await _completions(run) == []
    await well.sweep()
    assert len(await _completions(run)) == 1


@pytest.mark.parametrize("scope", ["field", "valve"])
async def test_an_emergency_stop_ends_the_whole_run_and_closes_its_valve(sealed_run, well, scope):
    """Released again before the runner looked: the run stays stopped (ADR-0060)."""
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await well.admin.execute(
        "INSERT INTO actuation_killswitch (tenant_id, scope, field_id, valve_id, active, reason,"
        " engaged_by) VALUES ($1::uuid, $4, $2, $3, FALSE, 'leak', 'u')",
        well.tenant,
        well.field_id if scope == "field" else None,
        well.actuator if scope == "valve" else None,
        scope,
    )
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("emergency_stop", "system-scheduler")
    assert await run.closes() == ["system-scheduler"]
    ((severity, text, told),) = await run.alerts()
    assert (severity, told) == ("critical", 1) and "emergency_stop" in text
    assert well.actuator in text and well.field_id in text
    assert len(await run.openings()) == 1


async def test_an_opening_the_device_never_confirmed_stops_the_run(sealed_run, well):
    run = sealed_run
    await run.start()
    assert await well.dispatch() == 1
    assert await run.passes() == {"waiting": 1}
    await run.decision(
        "UPDATE decision_execution_delivery_attempts SET claimed_at = now() - interval '3 minutes'"
        " WHERE execution_request_id = $1",
        (await run.openings())[0]["execution_request_id"],
    )
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("opening_not_confirmed", "system-scheduler")
    assert (await run.closes(), (await run.alerts())[0][0]) == (["system-scheduler"], "critical")
    await well.sweep()
    assert await well.states(run.req) == ["reserved", "reserved"], "nobody knows what flowed"


@pytest.mark.parametrize(
    "m3,minutes,reason,severity,closes",
    [
        (30, 10, "opening_volume_not_as_signed", "warning", 0),
        (None, 10, "opening_not_measured", "warning", 0),
        (40, 5, "opening_cut_short", "warning", 0),
        (40, 35, "closed_late", "warning", 0),
        (40, 0, "close_unconfirmed", "critical", 1),
    ],
)
async def test_an_opening_that_was_not_what_was_signed_is_the_last(
    sealed_run, m3, minutes, reason, severity, closes
):
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=m3, minutes=minutes)
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == (reason, "system-scheduler")
    assert len(await run.openings()) == 1 and len(await run.closes()) == closes
    assert [(level, told) for level, _, told in await run.alerts()] == [(severity, 1)]


async def _by_hand(well, run):
    await well.manual(_ago(20), _ago(10), "confirmed")


async def _balance_stated(well, run):
    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, created_by)"
        " VALUES ($1::uuid, $2, current_date + 2, 12, 'u-person')",
        well.tenant,
        well.field_id,
    )


async def _water_reported(well, run):
    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm, created_by,"
        " irrigation_reported_by) VALUES ($1::uuid, $2, current_date + 2, 6,"
        " 'water-balance-auto', 'u-person')",
        well.tenant,
        well.field_id,
    )


async def _another_open(well, run):
    await well.raw_command("open", _ago(15), "device_acked", _ago(15))


async def _another_open_confirmed_since(well, run):
    await well.raw_command("open", _ago(125), "device_acked", _ago(118))


async def _another_valve_of_the_field_opened(well, run):
    await well.raw_command("open", _ago(15), "device_acked", _ago(15), "another-valve")
    await well.admin.execute(
        "UPDATE device_commands_log SET payload = jsonb_build_object('field_id', $2::text)"
        " WHERE tenant_id = $1::uuid AND device_id = 'another-valve'",
        well.tenant,
        well.field_id,
    )


async def _by_hand_and_still_running(well, run):
    await well.manual(_ago(180), None, "started")


async def _by_hand_begun_before_and_stopped_since(well, run):
    await well.manual(_ago(180), _ago(10), "stopped")


async def _by_the_valve_route(well, run):
    await well._planted(
        "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, status,"
        " trigger_source) VALUES ($1::uuid, $2, $3, $4, 'completed', 'valve_api')",
        well.tenant,
        well.field_id,
        _ago(130),
        _ago(5),
    )


async def _written_before_the_decision(well):
    await well.admin.execute(
        "UPDATE water_ledger SET created_at = $2, updated_at = $2 WHERE field_id = $1",
        well.field_id,
        _ago(180),
    )


async def _farm_book(well, run):
    """The farm ledger's water of a day whose row the worker opened before the decision."""
    from api.platform_runtime import tenant_connection
    from api.water_ledger_auto import AUTO_CREATED_BY
    from api.water_ledger_compute import project_farm_water_to_ledger

    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, decision,"
        " created_by, created_at) VALUES ($1::uuid, $2, $3, 60, 'auto:daily_balance', $4, $5)"
        " ON CONFLICT (field_id, ledger_date) DO NOTHING",
        well.tenant,
        well.field_id,
        _today(),
        AUTO_CREATED_BY,
        _ago(180),
    )
    await _farm_record(well, _today(), _ago(1))
    async with tenant_connection(well._user()) as conn:
        await project_farm_water_to_ledger(
            conn,
            tenant_id=well.tenant,
            field_id=well.field_id,
            record_date=_today(),
            reporter="farmer",
            auto_created_by=AUTO_CREATED_BY,
        )


async def _more_water_on_a_stated_day(well, run):
    """A person's balance the decision knew, and an irrigation reported on top of it since."""
    day = _today() - dt.timedelta(days=1)
    await _person_posts(well, day, depletion_mm=60.0)
    await _written_before_the_decision(well)
    await _person_posts(well, day, irrigation_mm=20.0)


async def _stated_as_it_was_decided(well, run):
    """Half a minute before, by a clock that is not decision-service's."""
    decided = dt.datetime.fromisoformat((await run.state())["decided_at"])
    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, created_by,"
        " created_at) VALUES ($1::uuid, $2, current_date + 2, 12, 'u-person', $3)",
        well.tenant,
        well.field_id,
        decided - dt.timedelta(seconds=30),
    )


async def _farm_water(well, m3, recorded, *, day=0, **times):
    await _farm_record(well, _today() + dt.timedelta(days=day), recorded, **times)
    await well._planted(
        "UPDATE farm_water_records SET water_volume_m3 = $2 WHERE field_id = $1", well.field_id, m3
    )


async def _farm_water_unmeasured(well, run):
    await _farm_water(well, None, _ago(1))


async def _farm_water_of_yesterday(well, run):
    await _farm_water(well, 200, _ago(1), day=-1)


async def _farm_water_amended(well, run):
    await _farm_water(well, 200, _ago(400), completed=_ago(1))


async def _valve_run(well, started, stopped, status="completed", mm=None, valve=None):
    await well._planted(
        "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, status,"
        " volume_mm, valve_id, trigger_source)"
        " VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, 'valve_api')",
        well.tenant,
        well.field_id,
        started,
        stopped,
        status,
        mm,
        valve,
    )


async def _by_the_valve_route_and_still_running(well, run):
    await _valve_run(well, _ago(500), None, "running")


async def _another_open_published_since(well, run):
    command = await well.raw_command("open", _ago(125), "published")
    await well.admin.execute(
        "UPDATE device_commands_log SET published_at = $2 WHERE command_id = $1",
        command,
        _ago(118),
    )


async def _gauge(well, at, mm, *, field=None, sensor="rainfall", came=None):
    """A weather station of the field and what it measured; ``came``: when that reached us."""
    station = f"wx-{uuid.uuid4().hex[:8]}"
    await well.admin.execute(
        "INSERT INTO iot_devices (device_id, tenant_id, field_id, name, type)"
        " VALUES ($1, $2::uuid, $3, $1, 'weather_station')",
        station,
        well.tenant,
        field or well.field_id,
    )
    await well.admin.execute(
        "INSERT INTO device_telemetry (tenant_id, device_id, sensor_type, value, unit, recorded_at,"
        " received_at) VALUES ($1::uuid, $2, $3, $4, 'mm', $5, $6)",
        well.tenant,
        station,
        sensor,
        mm,
        at,
        came or at,
    )


async def _worker_day(well, et0=6.0, day=0):
    """The worker's row of today as it stood before the decision: 30 mm of rain, all forecast."""
    await well.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, et0_mm, rain_mm, rain_source,"
        " rain_provenance, created_by, created_at, updated_at) VALUES ($1::uuid, $2, $3, $4, 30,"
        " 'forecast', '{\"source\": \"open-meteo\"}', 'water-balance-auto', $5, $5)"
        " ON CONFLICT (field_id, ledger_date) DO UPDATE SET et0_mm = EXCLUDED.et0_mm",
        well.tenant,
        well.field_id,
        _today() + dt.timedelta(days=day),
        et0,
        _ago(180),
    )


async def _gauge_rained(well, run):
    await _gauge(well, _ago(10), 1)


async def _gauge_rained_in_showers(well, run):
    await _worker_day(well)
    await _gauge(well, _ago(100), 0.7)
    await _gauge(well, _ago(10), 0.6)


async def _gauge_rained_as_it_was_decided(well, run):
    """Half a minute before, by a clock that is not decision-service's."""
    await _gauge(well, _ago(120) - MIN / 2, 1)


async def _gauge_of_before_came_since(well, run):
    """It was off the network, so the decision could not know."""
    await _gauge(well, _ago(120 + 23 * 60), 1, came=_ago(5))


async def _gauge_rained_and_only_an_old_et0_is_known(well, run):
    await _worker_day(well, et0=10.0, day=-5)
    await _gauge(well, _ago(10), 1)


async def _forecast_rain_confirmed_by_a_person(well, run):
    await _worker_day(well)
    await _person_posts(well, _today(), rain_mm=30)


async def _rain_reported_as_it_was_decided(well, run):
    await _worker_day(well)
    await _rain_known(well, 9, at=_ago(120) - MIN / 2)


async def _rain_reported(well, run):
    await _worker_day(well)
    await _person_posts(well, _today(), rain_mm=1.3)


async def _rain_reported_of_yesterday(well, run):
    await _person_posts(well, _today() - dt.timedelta(days=1), rain_mm=9)


async def _rain_known(well, mm, at=None):
    """Rain a person had reported for today an hour before the decision, or at ``at``."""
    await _person_posts(well, _today(), rain_mm=mm)
    await well.admin.execute(
        "UPDATE water_ledger SET rain_provenance = jsonb_build_object('stated_at', $2::timestamptz)"
        " WHERE field_id = $1 AND rain_source IS NULL",
        well.field_id,
        at or _ago(180),
    )


async def _known_rain_raised(well, run):
    await _worker_day(well)
    await _rain_known(well, 1.0)
    await _person_posts(well, _today(), rain_mm=1.3)


async def _decided_again(well, run, state="approved", at=None, **other):
    """Another irrigation decision of the field, reviewed at ``at``."""
    tag = f"n-{uuid.uuid4().hex}"
    said = {"tenant": well.tenant, "field": well.field_id, "kind": "irrigation_mpc", **other}
    await run.decision(
        "INSERT INTO decision_record (decision_id, tenant_id, decision_type, stage, field_id,"
        " decision_value, review_state, candidate_lineage_id) VALUES ($1, $2::uuid, $4,"
        " 'candidate', $3, '{}', $5, $1)",
        tag,
        said["tenant"],
        said["field"],
        said["kind"],
        state,
    )
    if state != "pending_approval":
        await run.decision(
            "INSERT INTO decision_reviews (review_id, decision_id, tenant_id, action,"
            " previous_state, new_state, reason, reviewed_by, candidate_lineage_id,"
            " idempotency_key, request_hash, policy_version, reviewed_at) VALUES ($1, $1,"
            " $2::uuid, $4, 'pending_approval', $3, 'ok', 'r', $1, $1, $1, 'p1', $5)",
            tag,
            said["tenant"],
            state,
            {"approved": "approve", "rejected": "reject"}[state],
            at or dt.datetime.now(dt.UTC),
        )


async def _rained_and_decided_again(well, run):
    await _gauge_rained(well, run)
    await _decided_again(well, run)


RAIN_OR_A_DECISION_SINCE = [
    (_gauge_rained, "field_rained_since"),
    (_gauge_rained_in_showers, "field_rained_since"),
    (_gauge_rained_as_it_was_decided, "field_rained_since"),
    (_gauge_of_before_came_since, "field_rained_since"),
    (_gauge_rained_and_only_an_old_et0_is_known, "field_rained_since"),
    (_forecast_rain_confirmed_by_a_person, "field_rained_since"),
    (_rain_reported_as_it_was_decided, "field_rained_since"),
    (_rain_reported, "field_rained_since"),
    (_rain_reported_of_yesterday, "field_rained_since"),
    (_known_rain_raised, "field_rained_since"),
    (_decided_again, "newer_decision_for_field"),
]
SINCE_THE_DECISION = [
    *RAIN_OR_A_DECISION_SINCE,
    (_farm_water_unmeasured, "field_water_stated_since"),
    (_farm_water_of_yesterday, "field_water_stated_since"),
    (_farm_water_amended, "field_water_stated_since"),
    (_by_the_valve_route_and_still_running, "field_irrigated_by_hand_since"),
    (_another_open_published_since, "field_valve_opened_by_another_command"),
    (_by_hand, "field_irrigated_by_hand_since"),
    (_by_hand_and_still_running, "field_irrigated_by_hand_since"),
    (_by_hand_begun_before_and_stopped_since, "field_irrigated_by_hand_since"),
    (_by_the_valve_route, "field_irrigated_by_hand_since"),
    (_balance_stated, "field_water_stated_since"),
    (_water_reported, "field_water_stated_since"),
    (_farm_book, "field_water_stated_since"),
    (_more_water_on_a_stated_day, "field_water_stated_since"),
    (_stated_as_it_was_decided, "field_water_stated_since"),
    (_another_open, "field_valve_opened_by_another_command"),
    (_another_open_confirmed_since, "field_valve_opened_by_another_command"),
    (_another_valve_of_the_field_opened, "field_valve_opened_by_another_command"),
]


async def _farm_water_known(well):
    await _farm_water(well, 200, _ago(200))


async def _farm_water_of_nothing(well):
    await _farm_water(well, 0, _ago(1))


async def _farm_water_planned(well):
    await _farm_water(well, 200, _ago(1), day=1, status="planned")


async def _farm_water_cancelled(well):
    await _farm_water(well, 200, _ago(200), completed=_ago(1), status="cancelled")


async def _openings_that_never_opened(well):
    """By another command: refused by the device, or written by a simulation."""
    for state in ("device_rejected", "simulated"):
        command = await well.raw_command("open", _ago(15), "published")
        await well._planted(
            "UPDATE device_commands_log SET delivery_state = $2::text, device_rejected_at ="
            " CASE WHEN $2::text = 'device_rejected' THEN now() END WHERE command_id = $1",
            command,
            state,
        )


async def _valve_run_of_nothing(well):
    await _valve_run(well, _ago(30), _ago(5), mm=0)


async def _valve_run_closed_with_its_valve_before(well):
    """Never ended by itself, but its valve was recorded closed before the decision."""
    valve = f"v-{uuid.uuid4().hex}"
    await well._planted(
        "INSERT INTO irrigation_valves (valve_id, tenant_id, name, field_id, status,"
        " last_changed_at) VALUES ($1, $2::uuid, $1, $3, 'closed', $4)",
        valve,
        well.tenant,
        well.field_id,
        _ago(300),
    )
    await _valve_run(well, _ago(500), None, "running", valve=valve)


async def _stated_day_touched_without_water(well):
    await _person_posts(well, _today(), depletion_mm=60.0)
    await well.admin.execute(
        "UPDATE water_ledger SET created_at = $2, updated_at = now() WHERE field_id = $1",
        well.field_id,
        _ago(180),
    )


@pytest.mark.parametrize(
    "known",
    [
        _farm_water_known,
        _farm_water_of_nothing,
        _farm_water_planned,
        _farm_water_cancelled,
        _openings_that_never_opened,
        _valve_run_of_nothing,
        _valve_run_closed_with_its_valve_before,
        _stated_day_touched_without_water,
    ],
)
async def test_what_the_decision_knew_or_was_no_water_does_not_stop_the_run(
    sealed_run, well, known
):
    run = sealed_run
    await known(well)
    await run.start()
    await run.opens(_ago(60), m3=40)
    assert await run.passes() == {"opening_asked": 1}


async def _known_rain(well, run):
    """Forecast, of before the decision, too little, sent again, of another field, not rain."""
    await _worker_day(well)
    await _gauge(well, _ago(125), 40)
    await _gauge(well, _ago(120 + 25 * 60), 40, came=_ago(5))  # older than the day before
    await _gauge(well, _ago(10), 1.1)
    await _gauge(well, _ago(10), 40, sensor="soil_moisture")
    another = f"f-{uuid.uuid4().hex[:8]}"
    await well.admin.execute(
        "INSERT INTO fields (field_id, tenant_id, name) VALUES ($1, $2::uuid, 'x')",
        another,
        well.tenant,
    )
    await _gauge(well, _ago(10), 40, field=another)


async def _rain_the_decision_knew(well, run):
    await _worker_day(well)
    await _rain_known(well, 20)
    await _person_posts(well, _today(), rain_mm=20)  # sent again, or sent with something else


async def _one_small_shower_reported_twice(well, run):
    """0.7 and then 0.8 of 6 mm ET0: the second replaces the first, and 1.2 counts."""
    await _worker_day(well)
    await _person_posts(well, _today(), rain_mm=0.7)
    await _person_posts(well, _today(), rain_mm=0.8)
    await _gauge(well, _ago(10), 0.8)


async def _rain_of_exactly_the_share(well, run):
    await _worker_day(well, et0=5.0)
    await _person_posts(well, _today(), rain_mm=1.0)
    await _gauge(well, _ago(10), 1.0)


async def _less_than_the_share_of_the_latest_et0(well, run):
    await _worker_day(well, et0=1.0, day=-1)
    await _worker_day(well)
    await _gauge(well, _ago(10), 1.1)


async def _rain_of_long_ago_entered_now(well, run):
    await _worker_day(well, day=-402)
    await _person_posts(well, _today() - dt.timedelta(days=402), rain_mm=40)


async def _rain_corrected_to_none(well, run):
    await _worker_day(well)
    await _person_posts(well, _today(), rain_mm=20)
    await _person_posts(well, _today(), rain_mm=0)
    yesterday = _today() - dt.timedelta(days=1)  # and no ET0 is known of this one
    await _person_posts(well, yesterday, rain_mm=20)
    await _person_posts(well, yesterday, rain_mm=None)


async def _no_newer_decision(well, run):
    await _decided_again(well, run, "pending_approval")
    await _decided_again(well, run, "rejected")
    await _decided_again(well, run, at=_ago(121))
    await _decided_again(well, run, tenant=well.other)
    await _decided_again(well, run, field="another-field")
    await _decided_again(well, run, kind="fertilization")


@pytest.mark.parametrize(
    "known",
    [
        _known_rain,
        _rain_the_decision_knew,
        _one_small_shower_reported_twice,
        _rain_of_exactly_the_share,
        _less_than_the_share_of_the_latest_et0,
        _rain_of_long_ago_entered_now,
        _rain_corrected_to_none,
        _no_newer_decision,
    ],
)
async def test_rain_and_decisions_that_change_nothing_do_not_stop_the_run(sealed_run, well, known):
    run = sealed_run
    await known(well, run)
    await run.start()
    await run.opens(_ago(60), m3=40)
    assert await run.passes() == {"opening_asked": 1}


@pytest.mark.parametrize("happens,reason", RAIN_OR_A_DECISION_SINCE)
async def test_an_open_valve_is_closed_and_metered_before_the_run_ends(
    sealed_run, well, happens, reason
):
    """The owner's rule: stop what is left, close safely, count what was used, ask again."""
    run = sealed_run
    await run.start()
    await run.opens(_ago(5), minutes=None)
    await happens(well, run)
    assert await run.passes() == {"waiting": 1}
    assert await run.passes() == {"waiting": 1}, "one CLOSE, however often it is asked for"
    assert await run.closes() == ["system-scheduler"]
    assert (await run.ended(), await run.alerts()) == ((None, None), [])
    assert await well.states(run.req) == ["reserved", "reserved"], "until the water is counted"

    assert await well.dispatch() == 1, "the runner's own CLOSE goes to the valve"
    closing = await run.decision(
        "SELECT execution_request_id FROM decision_execution_requests"
        " WHERE run_opening IS NULL AND dispatch_authorization_id = $1",
        run.authorization,
        fetch="fetchval",
    )
    ack = {"tenant": well.tenant, "device": well.actuator, "command_id": closing}
    await well.device_ack(ack, _ago(4))
    await well.reading("water_meter_total", 1000, "m3", _ago(7))
    await well.reading("water_meter_total", 1005, "m3", _ago(1))
    later = dt.datetime.now(dt.UTC) + 20 * MIN
    assert await run.passes(now=later) == {"ended": 1}
    assert await run.ended() == (reason, "system-scheduler")
    assert await run.booked() == [5.0]
    ((severity, text, _),) = await run.alerts()
    assert severity == "warning" and reason in text
    assert len(await run.openings()) == 1
    await run.start()  # the same request sent again gets its old answer, and no new opening
    assert (await run.passes(now=later), len(await run.openings())) == ({}, 1)
    assert await well.dispatch() == 0
    await well.sweep()
    assert await _balance(well.ctx) == (5, 0, 995)


async def test_a_valve_that_never_confirms_the_runners_close_is_told_and_still_followed(
    sealed_run, well
):
    run = sealed_run
    await run.start()
    await run.opens(_ago(1), minutes=None)
    await _gauge_rained(well, run)
    assert (await run.passes(), await run.alerts()) == ({"waiting": 1}, [])
    for minutes in (3, 4):  # its signed length is ten
        assert await run.passes(now=_ago(-minutes)) == {"waiting": 1}
        ((severity, text, told),) = await run.alerts()
        assert (severity, told) == ("critical", 1) and well.actuator in text
    assert await run.ended() == (None, None)


@pytest.mark.parametrize("happens,reason", RAIN_OR_A_DECISION_SINCE)
async def test_an_opening_nobody_took_yet_is_never_handed_out(sealed_run, well, happens, reason):
    run = sealed_run
    await run.start()
    await happens(well, run)
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == (reason, "system-scheduler")
    assert (await run.closes(), await well.dispatch()) == (["system-scheduler"], 1), "the CLOSE"
    assert [o["state"] for o in await run.openings()] == ["queued"]
    ((severity, text, _),) = await run.alerts()
    assert severity == "warning" and well.actuator not in text


@pytest.mark.parametrize("seconds,stops", [(30, True), (90, False)])
async def test_a_stop_released_just_before_the_start_counts(sealed_run, well, seconds, stops):
    """Two clocks are compared, so the last minute before the start is asked about too."""
    run = sealed_run
    await well.admin.execute(
        "INSERT INTO actuation_killswitch (tenant_id, scope, field_id, active, reason,"
        " engaged_by, engaged_at) VALUES ($1::uuid, 'field', $2, FALSE, 'leak', 'u', $3)",
        well.tenant,
        well.field_id,
        dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds),
    )
    await run.start()
    await run.opens(_ago(60), m3=40)
    assert await run.passes() == ({"ended": 1} if stops else {"opening_asked": 1})
    assert (await run.ended())[0] == ("emergency_stop" if stops else None)


async def _withdrawn(well, run):
    await run.decision(
        "UPDATE decision_record SET review_state = 'rejected' WHERE decision_id = $1",
        run.plan_id,
    )


@pytest.mark.parametrize(
    "happens,reason",
    [
        *SINCE_THE_DECISION,
        (_withdrawn, "approval_not_standing"),
        # Both at once: the person is told of the decision, which is what to follow now.
        (_rained_and_decided_again, "newer_decision_for_field"),
    ],
)
async def test_what_the_decision_did_not_know_of_ends_the_run(sealed_run, well, happens, reason):
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await happens(well, run)
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == (reason, "system-scheduler")
    assert len(await run.openings()) == 1 and len(await run.alerts()) == 1


@pytest.mark.parametrize("happens,reason", SINCE_THE_DECISION)
async def test_a_run_does_not_start_on_water_the_decision_did_not_know_of(
    sealed_run, well, happens, reason
):
    run = sealed_run
    await happens(well, run)
    with pytest.raises(HTTPException) as refused:
        await run.start()
    from api.irrigation_automatic_reservation import refusal_reason

    assert (refused.value.status_code, refusal_reason(refused.value.detail)) == (409, reason)
    assert await run.openings() == []
    assert set(await well.states(run.req)) <= {"released", "cancelled"}, (
        "no water stays held for it"
    )


async def test_a_run_waits_for_the_last_ones_volume_on_a_field_without_a_reservation_too(
    sealed_run, well, monkeypatch
):
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "false")
    await well.irrigate(_ago(300))
    await well.sweep()
    with pytest.raises(HTTPException) as refused:
        await sealed_run.start()
    assert refused.value.detail["code"] == "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED"


async def _balance_known(well):
    await _person_posts(well, _today(), depletion_mm=60.0)


async def _report_known(well):
    await _person_posts(well, _today(), irrigation_mm=3.0)


@pytest.mark.parametrize("known", [_balance_known, _report_known])
async def test_water_the_balance_cannot_take_was_measured_all_the_same(sealed_run, well, known):
    """The day is a person's, as the platform asks them to state it before a new decision."""
    run = sealed_run
    await known(well)
    await _written_before_the_decision(well)
    await run.start()
    await run.opens(_ago(60), m3=40)
    assert await run.passes() == {"opening_asked": 1}
    assert not await well.admin.fetchval(
        "SELECT bool_or(status <> 'persisted') FROM irrigation_water_ledger_reconciliations"
        " WHERE field_id = $1",
        well.field_id,
    ), "the field's balance did not take it"
    await run.opens(_ago(30), m3=40)
    assert await run.passes() == {"ended": 1}
    assert (await run.ended(), await run.alerts()) == (("completed", "system-scheduler"), [])
    await well.sweep()
    assert await _balance(well.ctx) == (80, 0, 920), "the well knows what flowed"
    assert (await _refused_request(well))[1] == "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED"
    assert await _completions(run) == [], "nor is a run learned from that no balance holds"
    await _person_posts(well, _today(), irrigation_mm=0)  # the day never held that water


async def test_a_pass_that_read_the_run_before_its_next_opening_does_not_end_it_open(
    sealed_run, well, monkeypatch
):
    """Two passes overlap: the slow one still sees the first opening as the last."""
    from api.decision_service_client import list_live_automatic_runs

    run, rt = sealed_run, well.rt
    await run.start()
    await run.opens(_ago(60), m3=40)
    (stale,), old_state = await list_live_automatic_runs(tenant_id=well.tenant), await run.state()
    assert await run.passes() == {"opening_asked": 1}
    await run.opens(_ago(1), minutes=0)
    await _by_hand(well, run)
    with monkeypatch.context() as patch:

        async def as_it_was(*_a, **_k):
            return old_state

        patch.setattr(rt, "_read_plan_state", as_it_was)
        with pytest.raises(HTTPException) as refused:
            await rt.advance_automatic_run(well._user(), stale)
    assert (refused.value.status_code, await run.ended()) == (409, (None, None))
    # A list that is old costs nothing: the run itself is read again.
    assert await rt.advance_automatic_run(well._user(), stale) == {"outcome": "waiting"}
    # And the milder alert the slow pass wrote does not silence the one about the open valve.
    assert await run.passes(now=_ago(-20)) == {"ended": 1}
    assert await run.ended() == ("close_unconfirmed", "system-scheduler")
    assert sorted(level for level, _, _ in await run.alerts()) == ["critical", "warning"]
    assert await run.closes() == ["system-scheduler"]


async def _given_back(well, run):
    from api import irrigation_automatic_reservation as reservation

    async with well.admin.transaction():
        await reservation._cancel_group(
            well.admin,
            tenant_id=well.tenant,
            dispatch_authorization_id=run.authorization,
            reason="given_back",
        )


async def _settled_already(well, run):
    await well._planted(
        "UPDATE irrigation_resource_reservations SET state = 'released', released_at = now(),"
        " aquifer_settled_proven_m3 = 40, aquifer_settled_at = now(),"
        " aquifer_settled_xact = pg_current_xact_id(), aquifer_settled_budget_id ="
        " (SELECT id FROM irrigation_water_allocations WHERE tenant_id = $2::uuid LIMIT 1)"
        " WHERE execution_ref_id = $1",
        run.authorization,
        well.tenant,
    )


@pytest.mark.parametrize("no_longer_held", [_given_back, _settled_already])
async def test_no_further_opening_once_the_runs_water_is_not_held(sealed_run, well, no_longer_held):
    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)
    await no_longer_held(well, run)
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("run_water_no_longer_held", "system-scheduler")
    assert len(await run.openings()) == 1


async def test_a_command_by_hand_that_carries_the_runs_name_is_another_command(sealed_run, well):
    """The runner reads its opening from what the dispatcher sent, whoever copied its payload."""
    run = sealed_run
    await run.start()
    first = await run.opens(_ago(60), m3=40)
    copied = await well.raw_command("open", _ago(20), "device_acked", _ago(20))
    await well.admin.execute(
        "UPDATE device_commands_log SET payload = (SELECT payload FROM device_commands_log"
        " WHERE command_id = $2) WHERE command_id = $1",
        copied,
        first,
    )
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("field_valve_opened_by_another_command", "system-scheduler")


async def test_passes_that_stop_a_run_at_once_tell_people_once(sealed_run, well):
    run = sealed_run
    await run.start()
    live = (await run.state())["automatic_run"]
    for reason, look, told in (
        ("rained_since", False, ["warning"]),
        ("close_unconfirmed", True, ["critical", "warning"]),
        ("emergency_stop", True, ["critical", "warning"]),
    ):
        step = well.rt.RunStep("end", reason, True, look)
        await asyncio.gather(
            *(well.rt._alert_run_stopped(well._user(), live, step) for _ in range(8))
        )
        alerts = await run.alerts()
        assert sorted(level for level, _, _ in alerts) == told
        assert {count for _, _, count in alerts} == {1}, "one event each"


async def test_a_person_starts_a_run_with_its_first_opening_only(sealed_run):
    with pytest.raises(HTTPException) as refused:
        await sealed_run.start(run_opening=2)
    assert refused.value.detail == "automatic_run_starts_with_its_first_opening"
    first = await sealed_run.start(run_opening=1)
    again = await sealed_run.start()
    assert again["execution_request_id"] == first["execution_request_id"]


async def test_a_pass_that_fails_in_the_middle_of_a_stop_is_repeated_without_a_trace(
    sealed_run, well, monkeypatch
):
    """The alert and the CLOSE were written, the end was not: the next pass ends the run."""
    from api import decision_service_client as client

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), minutes=0)
    real, asked = client.end_automatic_run, []

    async def unavailable(*args, **kw):
        asked.append(args)
        raise HTTPException(503, "down")

    monkeypatch.setattr(client, "end_automatic_run", unavailable)
    assert await run.passes() == {"failed": 1}
    assert len(asked) == 1 and await run.ended() == (None, None)
    monkeypatch.setattr(client, "end_automatic_run", real)
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("close_unconfirmed", "system-scheduler")
    assert (len(await run.closes()), len(await run.alerts())) == (1, 1)


async def test_a_run_is_not_ended_while_its_close_could_not_be_asked_for(
    sealed_run, well, monkeypatch
):
    """People are told at once; the CLOSE is asked for again as long as nobody answered it."""
    from api import decision_service_client as client

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), minutes=0)

    async def down(*_a, **_k):
        raise HTTPException(503, "down")

    with monkeypatch.context() as patch:
        patch.setattr(client, "create_execution_request", down)
        for _ in range(2):
            assert await run.passes() == {"failed": 1}
        assert (await run.ended(), len(await run.alerts())) == ((None, None), 1)
    assert await run.passes() == {"ended": 1}
    assert (len(await run.closes()), len(await run.alerts())) == (1, 1)


async def test_a_stop_that_cannot_be_read_neither_opens_nor_ends_the_run(
    sealed_run, well, monkeypatch
):
    from shared import actuation_killswitch as killswitch

    run = sealed_run
    await run.start()
    await run.opens(_ago(60), m3=40)

    async def unreadable(*_a, **_k):
        return True, killswitch.FAIL_CLOSED_REASON

    with monkeypatch.context() as patch:
        patch.setattr(killswitch, "is_actuation_halted", unreadable)
        assert await run.passes() == {"failed": 1}
    assert (len(await run.openings()), await run.ended()) == (1, (None, None))
    assert await run.passes() == {"opening_asked": 1}


async def test_a_run_no_pass_could_follow_is_ended_after_its_day(sealed_run, monkeypatch):
    run = sealed_run
    await run.start()

    async def broken(*_a, **_k):
        raise RuntimeError("no")

    monkeypatch.setattr(run.well.rt, "_see_run", broken)
    assert await run.passes() == {"failed": 1}
    await run.decision(
        "UPDATE decision_automatic_irrigation_runs SET started_at = now() - interval '26 hours'"
        " WHERE dispatch_authorization_id = $1",
        run.authorization,
    )
    assert await run.passes() == {"ended": 1}
    assert await run.ended() == ("run_not_followed", "system-scheduler")
    assert (await run.alerts())[0][0] == "critical"


async def test_execution_feedback_reads_complete_sealed_run_without_writing(
    sealed_run, well, monkeypatch
):
    """Use the real decision owner, producer, reconciliations and completion receipt."""
    from api.routers import execution_feedback as feedback

    run = sealed_run
    await well.admin.execute(
        "INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,status)"
        " VALUES($1,$2,$3::uuid,'[\"wheat\"]',CURRENT_DATE-30,'active')",
        well.season_id,
        well.field_id,
        well.tenant,
    )
    monkeypatch.setenv("FEATURE_EXECUTION_FEEDBACK", "1")
    strict = {"strict_decision_service_required": True}
    monkeypatch.setattr(
        feedback, "get_platform_decision_sor_mode", lambda: SimpleNamespace(**strict)
    )

    async def whole():
        return await feedback.execution_feedback_endpoint(user=well._user())

    async def report():
        value = await whole()
        item = next(d for d in value["decisions"] if d["decision_id"] == run.plan_id)
        assert value["closure_rate"] is None and not item["outcome_measured"]
        return item

    assert (await report())["execution_evidence"]["status"] == "no_bound_automatic_delivery"
    told = (await whole())["provenance"]
    assert told["execution_scope"] == "verified_automatic_water_delivery_only"
    assert "unfinished_numbered_runs" in told["excluded_execution_scopes"]
    await run.start()
    await run.opens(_ago(60), m3=41)
    assert await run.passes() == {"opening_asked": 1}
    await well.sweep()
    assert (await report())["loop_status"] == "execution_unknown"
    await run.opens(_ago(30), m3=38)
    assert await run.passes() == {"ended": 1}
    await well.sweep()
    (event,) = await _completions(run)
    item = await report()
    assert item["loop_status"] == "executed_unmeasured", item
    (delivery,) = item["execution_evidence"]["deliveries"]
    assert delivery["applied_volume_m3"] == pytest.approx(79)
    assert delivery["planned_volume_m3"] >= 79
    assert delivery["actual_depth_mm"] == pytest.approx(3.95)
    assert delivery["volume_quality"] == "measured_meter"
    assert delivery["water_ledger_event_digest"] == event["payload"]["ledger_event_digest"]
    assert delivery["opening_count"] == 2
    assert await _completions(run) == [event]
    assert not await well.admin.fetch(
        "SELECT 1 FROM irrigation_outcome_evidence WHERE execution_plan_id=$1", run.plan_id
    ), "GET must not persist learning evidence"
    # A pointer with the right plan/count but the wrong aggregate digest is not completion.
    await well._planted(
        "UPDATE events SET payload = jsonb_set(payload,'{ledger_event_digest}',to_jsonb($2::text))"
        " WHERE event_id=$1::uuid",
        event["event_id"],
        "0" * 64,
    )
    try:
        refused = await report()
        assert refused["loop_status"] == "execution_unknown"
        assert refused["execution_evidence"]["partial"] is True
    finally:
        await well._planted(
            "UPDATE events SET payload=$2::jsonb WHERE event_id=$1::uuid",
            event["event_id"],
            json.dumps(event["payload"]),
        )
    # The receipt is coupled to the booked opening, not merely to a plan's ID.
    booking_id = delivery["opening_run_ids"][0]
    await well._planted(
        "UPDATE irrigation_water_ledger_reconciliations SET applied_volume_m3=applied_volume_m3+1"
        " WHERE run_id=$1::uuid",
        booking_id,
    )
    try:
        assert (await report())["loop_status"] == "execution_unknown"
    finally:
        await well._planted(
            "UPDATE irrigation_water_ledger_reconciliations SET applied_volume_m3=applied_volume_m3-1"
            " WHERE run_id=$1::uuid",
            booking_id,
        )
    # One opening's times, or the receipt of its OPEN, were changed after they were written.
    of_run = " WHERE run_id=$1::uuid"
    for table, change, back in (
        ("canonical_as_applied_irrigation_truths", "actual_end_at=actual_end_at + interval '1 s'",
         "actual_end_at=actual_end_at - interval '1 s'"),
        ("as_applied_irrigation_receipts", "payload_digest=reverse(payload_digest)",
         "payload_digest=reverse(payload_digest)"),
    ):  # fmt: skip
        await well._planted(f"UPDATE {table} SET {change}{of_run}", booking_id)
        try:
            assert (await report())["loop_status"] == "execution_unknown", table
        finally:
            await well._planted(f"UPDATE {table} SET {back}{of_run}", booking_id)
    await _refuses_what_does_not_belong_together(feedback, monkeypatch, report)
    # The owner's answer is about another tenant, or about another field.
    owner_state = feedback.get_execution_plan_state
    for key in ("tenant_id", "field_id"):

        async def of_another(*args, _key=key, **kwargs):
            return {**(await owner_state(*args, **kwargs)), _key: "other"}

        with monkeypatch.context() as answered:
            answered.setattr(feedback, "get_execution_plan_state", of_another)
            assert (await report())["loop_status"] == "execution_unknown", key
    assert (await report())["loop_status"] == "executed_unmeasured"
    assert not await well.admin.fetch(
        "SELECT 1 FROM irrigation_outcome_evidence WHERE execution_plan_id=$1", run.plan_id
    )
    # The field was taken from this person while the owner was being asked: nothing of it is told.
    seen, looks = feedback.visible_rows, []

    async def then_taken(user, rows):
        looks.append(len(rows))
        return await seen(user, rows) if len(looks) == 1 else []

    with monkeypatch.context() as taken:
        taken.setattr(feedback, "visible_rows", then_taken)
        after = await whole()
    assert len(looks) == 2 and looks[1]
    assert after["decisions"] == [] and after["totals"]["executed"] == 0
    # The platform's own store: a dispatch and an outcome spelled like the decision prove nothing.
    strict["strict_decision_service_required"] = False
    await well.admin.execute(
        "INSERT INTO execution_ledger(ledger_id,tenant_id,decision_id,field_id,action_type,outcome,"
        "content_hash) VALUES($1,$2::uuid,$3,$4,'irrigation','executed','x')",
        uuid.uuid4().hex,
        well.tenant,
        run.plan_id,
        well.field_id,
    )
    await well.admin.execute(
        "INSERT INTO outcome_record(outcome_id,tenant_id,decision_id,field_id,planned,actual,"
        "metrics,success) VALUES($1,$2::uuid,$3,$4,'{}','{}','{}',true)",
        uuid.uuid4().hex,
        well.tenant,
        run.plan_id,
        well.field_id,
    )
    await well.admin.execute(
        "INSERT INTO decision_record(decision_id,tenant_id,decision_type,field_id,decision_value)"
        " VALUES($1,$2::uuid,'irrigation',$3,'{}') ON CONFLICT DO NOTHING",
        run.plan_id,
        well.tenant,
        well.field_id,
    )
    assert (await report())["loop_status"] == "execution_unknown"
    old = await whole()
    assert old["totals"]["measured"] == old["totals"]["closed_ok"] == 0
    assert old["provenance"]["decision_window_may_be_truncated"] is False
    monkeypatch.setattr(feedback, "_MAX_DECISIONS", 1)
    assert (await whole())["provenance"]["decision_window_may_be_truncated"] is True


async def _refuses_what_does_not_belong_together(feedback, monkeypatch, report):
    """The run as it was read, altered and sealed again: every digest holds, the run does not."""
    from api.canonical_as_applied_irrigation import (
        CanonicalAsAppliedIrrigationTruth,
        as_applied_truth_to_water_ledger_event,
        fixed_block_truth_digest,
    )
    from api.irrigation_closed_loop_learning import openings_digest

    check, read = feedback.sealed_delivery, []

    def keep(row, *args, **kw):
        read.append(({k: json.loads(v) if isinstance(v, str) else v for k, v in row.items()}, args))
        return check(row, *args, **kw)

    with monkeypatch.context() as reading:
        reading.setattr(feedback, "sealed_delivery", keep)
        await report()
    (as_read,) = read

    def judged(alter, after_sealing=lambda _row: None):
        row, (decision, tenant, state) = copy.deepcopy(as_read)
        alter(row, state)
        for opening in row["openings"]:
            truth, booking = opening["truth_row"], opening["booking"]
            snapshot = truth["snapshot"]
            snapshot["actual_end_at"] = truth["actual_end_at"]
            snapshot["as_applied_digest"] = fixed_block_truth_digest(snapshot)
            truth["as_applied_digest"] = booking["as_applied_digest"] = snapshot[
                "as_applied_digest"
            ]
            booking["truth"], booking["observed_at"] = snapshot, snapshot["actual_end_at"]
            event = as_applied_truth_to_water_ledger_event(
                CanonicalAsAppliedIrrigationTruth(**snapshot)
            )
            opening["ledger_digest"] = event["ledger_event_digest"]
            booking["water_ledger_event_digest"] = event["ledger_event_digest"]
        row["events"][0]["payload"]["ledger_event_digest"] = openings_digest(
            [opening["ledger_digest"] for opening in row["openings"]]
        )
        after_sealing(row)
        return check(row, decision, tenant, state, max_openings=64)

    def moved(value, seconds):
        return (dt.datetime.fromisoformat(value) + dt.timedelta(seconds=seconds)).isoformat()

    def another_receipt(row, _state):
        row["openings"][0]["truth_row"]["snapshot"]["source_receipt_digests"] = ["0" * 64]

    def one_request_twice(_row, state):
        first, second = state["automatic_run"]["openings"]
        second["execution_request_id"] = first["execution_request_id"]

    def overlapping(row, _state):
        first, second = (opening["truth_row"] for opening in row["openings"])
        first["actual_end_at"] = moved(second["actual_start_at"], 1)

    def ended_before_its_last_opening(row, state):
        end = row["openings"][-1]["truth_row"]["actual_end_at"]
        state["automatic_run"]["ended_at"] = moved(end, -1)

    def started_later_than_its_receipt(row, _state):
        truth = row["openings"][0]["truth_row"]
        later = moved(truth["actual_start_at"], 1)
        truth["actual_start_at"] = truth["snapshot"]["actual_start_at"] = later

    def one_run_twice(row, _state):
        first, second = row["openings"]
        second["run_row"]["id"] = second["booking"]["run_id"] = first["run_row"]["id"]

    def finished_at_another_time(row, _state):
        row["events"][0]["occurred_at"] = moved(row["events"][0]["occurred_at"], -1)

    def booked_as_another_entry(row):
        first, second = row["openings"]
        first["booking"]["water_ledger_event_digest"] = second["ledger_digest"]

    def one_entry_for_both_openings(row):
        first, second = row["openings"]
        second["ledger_digest"] = first["ledger_digest"]
        second["booking"]["water_ledger_event_digest"] = first["ledger_digest"]
        row["events"][0]["payload"]["ledger_event_digest"] = openings_digest(
            [first["ledger_digest"]] * 2
        )

    assert judged(lambda *_: None)["opening_count"] == 2
    for after_sealing in (booked_as_another_entry, one_entry_for_both_openings):
        with pytest.raises(ValueError, match="sealed execution evidence mismatch"):
            print(after_sealing.__name__, judged(lambda *_: None, after_sealing))
    for alter in (
        started_later_than_its_receipt,
        one_run_twice,
        finished_at_another_time,
        another_receipt,
        one_request_twice,
        overlapping,
        ended_before_its_last_opening,
    ):
        with pytest.raises(ValueError, match="sealed execution evidence mismatch"):
            print(alter.__name__, judged(alter))


async def test_completion_recovery_rotates_old_plans_and_shares_one_budget(well, monkeypatch):
    """Rotate through real bookings via the application pool, even when the owner declines."""
    from api.platform_runtime import tenant_connection

    rt, tenant, user = well.rt, well.tenant, well._user()
    async with tenant_connection(user) as conn:
        assert await conn.fetchval("SELECT row_security_active('as_applied_irrigation_runs')")
        await conn.execute(
            """WITH runs AS (
              INSERT INTO as_applied_irrigation_runs (
                id,tenant_id,field_id,season_id,machine_id,controller_id,decision_id,authorization_id,
                execution_plan_id,plan_digest,planned_depth_mm,planned_volume_m3,planned_area_ha,
                irrigation_capability_digest,commissioning_certification_digest,decision_content_digest,
                created_at,application_profile,actuator_device_id,run_opening)
              SELECT gen_random_uuid(),$1::uuid,'field','season',gen_random_uuid(),gen_random_uuid(),
                'decision','auth','p'||lpad(greatest(i,0)::text,3,'0'),repeat('a',64),1,10,1,
                repeat('b',64),repeat('c',64),repeat('d',64),
                CASE WHEN i=0 THEN now() ELSE now()-interval '8 days' END,
                'fixed_block_valve','device',CASE WHEN i=0 THEN 2 ELSE 1 END
              FROM generate_series(-1,451) AS i
              RETURNING *)
              INSERT INTO irrigation_water_ledger_reconciliations
                (tenant_id,run_id,field_id,season_id,execution_plan_id,as_applied_digest,
                 ledger_event_digest,ledger_date,applied_depth_mm,applied_volume_m3,status,payload)
              SELECT tenant_id,id,field_id,season_id,execution_plan_id,
                encode(sha256(uuid_send(id)),'hex'),encode(sha256(uuid_send(id)),'hex'),
                current_date,1,10,'reconciled','{}'::jsonb FROM runs
              WHERE execution_plan_id!='p000' OR run_opening=2""",
            tenant,
        )
        # p000's old unbooked opening must keep the younger booking out of the queue.
        page = await conn.fetch(rt._UNREPORTED_RUNS_SQL, tenant, "", 400)
        assert len(page) == 400 and page[0]["authorization_id"] is None

    calls = []
    try:

        async def refuse(plan_id, *, tenant_id):
            assert tenant_id == tenant
            calls.append(plan_id)
            return {}

        monkeypatch.setattr(rt, "_read_plan_state", refuse)
        current = rt._Pass()
        now = dt.datetime.now(dt.UTC)
        await rt._report_finished_runs(user, current=current, now=now, early=True)
        assert len(calls) == 100
        await rt._report_finished_runs(user, current=current, now=now)
        await rt._report_finished_runs(user, current=current, now=now)
        assert len(calls) == len(current.completion_attempts[tenant]) == 200
        await rt._report_finished_runs(user, current=rt._Pass(), now=now)
        await rt._report_finished_runs(user, current=rt._Pass(), now=now, early=True)
        assert calls[:451] == [f"p{i:03}" for i in range(1, 452)]
        assert "p000" not in calls
    finally:
        rt._COMPLETION_CURSOR.pop(tenant, None)


async def test_completion_recovery_cannot_outlive_pass_or_ignore_cancellation(well):
    from contextlib import AsyncExitStack

    from api.platform_runtime import get_pool

    rt, user = well.rt, well._user()
    current = rt._Pass()

    async def report():
        await rt._report_finished_runs(user, current=current, now=dt.datetime.now(dt.UTC))

    # Occupy the real app connections. A read must wait until timeout or cancellation.
    pool = get_pool()
    async with AsyncExitStack() as stack:
        for _ in range(pool.get_max_size()):
            await stack.enter_async_context(pool.acquire())
        assert pool.get_idle_size() == 0
        current.owner_down = "offline"
        await asyncio.wait_for(report(), 1)
        current.owner_down = None
        current.deadline = 0
        await asyncio.wait_for(report(), 1)
        current.deadline = rt.time.monotonic() + 0.05
        await asyncio.wait_for(report(), 1)
        assert rt.time.monotonic() >= current.deadline
        current = rt._Pass()
        task = asyncio.create_task(report())
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with pool.acquire(timeout=1) as conn:
        assert await conn.fetchval("SELECT 1") == 1


async def test_completion_before_exhausted_sweep_is_durable_once(sealed_run, well, monkeypatch):
    from api import irrigation_automatic_reservation as reservation

    await _booked_but_untold(sealed_run, well)
    current = well.rt._Pass()
    original = reservation.sweep_held_water

    async def consume_budget(*args, **kwargs):
        assert len(await _completions(sealed_run)) == 1
        current.deadline = 0
        return await original(*args, **kwargs)

    monkeypatch.setattr(reservation, "sweep_held_water", consume_budget)
    token = well.rt._PASS.set(current)
    try:
        await well.rt.settle_tenant_dispatches(well._user())
    finally:
        well.rt._PASS.reset(token)
    await well.sweep()
    assert len(await _completions(sealed_run)) == 1


async def test_page_read_timeout_is_not_a_pass_deadline_and_late_reporting_recovers(
    sealed_run, well, monkeypatch, caplog
):
    await _booked_but_untold(sealed_run, well)
    rt = well.rt
    user = well._user()
    fetch = asyncpg.Connection.fetch
    attempts = []

    async def interrupted(conn, query, *args, **kwargs):
        if query == rt._UNREPORTED_RUNS_SQL:
            attempts.append(query)
            if len(attempts) <= 2:
                raise TimeoutError("page fetch interrupted")
        return await fetch(conn, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetch", interrupted)
    # A provider timeout is a real error while the outer budget is still live.
    with pytest.raises(TimeoutError, match="page fetch interrupted"):
        await rt._report_finished_runs(user, current=rt._Pass(), now=dt.datetime.now(dt.UTC))
    assert await _completions(sealed_run) == []
    # The next early read fails too. Settlement and the late retry must still run.
    await rt.settle_tenant_dispatches(user)
    assert "early sealed run reporting failed" in caplog.text
    assert len(attempts) == 3
    assert len(await _completions(sealed_run)) == 1
    await well.sweep()
    assert len(await _completions(sealed_run)) == 1
