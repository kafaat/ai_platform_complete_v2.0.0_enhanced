"""ADR-0058 — a well's water from the execute route to the scheduler's settlement, live PostgreSQL.

The chain of ``test_automatic_settlement_sweep_live_pg.py`` (a real decision-service process, the
actuator's dispatch and ack code, the platform's own sweep) on the well field of
``test_manual_irrigation_reservation_live_pg.py``, with one difference: the authorization is
executed through the platform's route, which reserves the water first. Nothing here calls the
reservation, the producer or the settlement. Budgets are synthetic and no valve is moved.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import asyncpg
import pytest
from fastapi import HTTPException
from test_aquifer_budget_live_pg import _scope
from test_manual_irrigation_reservation_live_pg import (
    _balance,
    _budget,
    manual_live,  # noqa: F401 — the fixture this module builds on
)

from tests_v9.test_automatic_settlement_sweep_live_pg import (
    MIN,
    World,
    _ago,
    _one,
    decision_service,  # noqa: F401 — the fixture this module builds on
)

pytestmark = pytest.mark.integration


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
    assert (err.value.status_code, err.value.detail) == (409, "AQUIFER_FIELD_WATER_ALREADY_HELD")
    assert await well.dispatch() == 1
    await well.device_ack(first, opened)
    await well.act("close", opened + 20 * MIN)
    await well.metered(opened - 2 * MIN, opened + 22 * MIN, 80.0)
    await well.sweep()
    with pytest.raises(HTTPException) as err:  # decided within the clocks' tolerance of the record
        await well.request("open")
    assert err.value.detail == "AQUIFER_DOSE_DECIDED_BEFORE_LAST_RUN_RECORDED"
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
