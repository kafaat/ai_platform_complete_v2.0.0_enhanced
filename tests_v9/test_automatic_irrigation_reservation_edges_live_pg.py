"""Cases of the automatic irrigation reservation that its other tests leave open.

Each closes a gap: a small fault in the reservation that the lab's selected tests did not
notice. They came with the independent lab's receipt for the carrier that merged the reservation (PR 2053).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import HTTPException
from test_aquifer_budget_live_pg import AQUIFER as SYNTHETIC
from test_aquifer_budget_live_pg import AUTHORITY as DECLARED
from test_aquifer_budget_live_pg import _insert_budget
from test_automatic_irrigation_reservation_live_pg import (  # noqa: F401
    FLAG,
    HELD,
    HOUR,
    MINUTE,
    NOT_SENT,
    OTHER_AQUIFER,
    STALE,
    UNBOOKED,
    Run,
    _balance,
    _budget,
    _dispatched,
    _execute,
    _flag_events,
    _flow,
    _owner_says,
    _preopen,
    _reassign,
    _refused,
    _rows,
    _scope,
    _state_balance,
    _states,
    _unreserved,
    _user,
    _well_graph,
    auto,
    manual_live,
)
from test_manual_irrigation_reservation_live_pg import _gate_that_looks, _until_waiting

pytestmark = pytest.mark.integration
KEPT = ["reserved", "reserved"]


async def _zone(ctx, label, *fields):
    for field in fields:
        await ctx["admin"].execute(
            "INSERT INTO management_zones (zone_id, field_id, tenant_id) VALUES ($1,$2,$3)",
            label,
            field,
            ctx["tenant"],
        )


async def test_a_source_that_cannot_be_resolved_refuses_the_opening(auto, monkeypatch):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    # imported first: it binds the function by name, and must keep the real one for later tests
    from api import irrigation_authoritative_reservation, irrigation_source_binding  # noqa: F401

    async def unresolved(*_a, **_k):
        return "water_source_binding_unresolved"

    monkeypatch.setattr(irrigation_source_binding, "aquifer_allocation_blocker", unresolved)
    authorization = ctx["owner"].authorize(ctx["f1"])
    assert await _refused(ctx, authorization) == (409, "water_source_binding_unresolved")
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_a_plan_over_two_fields_is_refused(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    await _zone(ctx, "north", ctx["f1"])
    await _zone(ctx, "south", ctx["f2"])
    authorization = ctx["owner"].authorize(None, target_zone_ids=["north", "south"])
    assert await _refused(ctx, authorization) == (409, "AQUIFER_TARGET_FIELD_AMBIGUOUS")
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


@pytest.mark.parametrize("salty", ["f1", "f2"])
async def test_the_soil_of_every_field_of_a_plan_is_asked(auto, salty):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    await _zone(ctx, "north", ctx["f1"])
    await _zone(ctx, "south", ctx["f2"])
    sample = str(uuid4())
    await ctx["admin"].execute(
        "INSERT INTO lab_samples (sample_id, tenant_id, field_id, kind, sampled_on, depth_cm_from,"
        " depth_cm_to, latitude, longitude, status, created_by) VALUES ($1, $2::uuid, $3, 'soil',"
        " CURRENT_DATE - 1, 30, 60, 15.4, 44.2, 'approved', 'lab')",
        sample,
        ctx["tenant"],
        ctx[salty],
    )
    await ctx["admin"].execute(
        "INSERT INTO soil_lab_results (result_id, tenant_id, sample_id, analyte, value_json, unit,"
        " method_code, quality_status, observed_at, approved_by, approved_at) VALUES ($1, $2::uuid,"
        " $3, 'ec_dsm', '12', 'dS/m', 'saturated_paste', 'approved', now(), 'reviewer', now())",
        uuid4(),
        ctx["tenant"],
        sample,
    )
    authorization = ctx["owner"].authorize(None, target_zone_ids=["north", "south"])
    assert await _refused(ctx, authorization) == (409, "SOIL_SALINITY_REVIEW_REQUIRED")
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_the_plan_must_be_named_where_the_actuator_reads_it(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    plan_id = ctx["owner"].plans[authorization]["execution_plan_id"]
    payload = {
        "device_id": "valve-1",
        "command": "open_valve",
        "execution_plan_id": plan_id,
        "payload": {"duration_sec": 900},
    }
    assert await _refused(ctx, authorization, command_payload=payload) == (
        409,
        "AQUIFER_COMMAND_NOT_BOUND_TO_PLAN",
    )
    assert ctx["owner"].asked == []


async def test_an_owner_that_does_not_say_whether_a_request_exists_is_refused(auto, monkeypatch):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    from api import decision_service_client

    read = ctx["owner"].get_execution_plan_state

    async def older(plan_id, *, tenant_id=None):
        state = await read(plan_id, tenant_id=tenant_id)
        del state["execution_request"]
        return state

    monkeypatch.setattr(decision_service_client, "get_execution_plan_state", older)
    authorization = ctx["owner"].authorize(ctx["f1"])
    assert await _refused(ctx, authorization) == (503, "AQUIFER_PLAN_STATE_INCOMPLETE")
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_a_database_failure_while_holding_is_a_named_503(auto, monkeypatch):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    from api import irrigation_automatic_reservation as mod

    async def fails(*_a, **_k):
        raise asyncpg.exceptions.DeadlockDetectedError("deadlock detected")

    monkeypatch.setattr(mod, "_groups", fails)
    authorization = ctx["owner"].authorize(ctx["f1"])
    assert await _refused(ctx, authorization) == (503, "AQUIFER_RESERVATION_UNAVAILABLE")
    assert ctx["owner"].asked == []


async def test_a_zone_label_of_two_fields_resolves_to_neither(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    await _zone(ctx, "zone-1", ctx["f1"], ctx["f2"])
    await _zone(ctx, "zone-2", ctx["f1"])
    authorization = ctx["owner"].authorize(None, target_zone_ids=["zone-1"])
    assert await _refused(ctx, authorization) == (409, "AQUIFER_TARGET_FIELD_UNRESOLVED")
    alone = ctx["owner"].authorize(None, target_zone_ids=["zone-2"])
    # A unique parent is still not the area of its zone.
    assert await _refused(ctx, alone) == (409, "target_zone_mismatch")
    assert ctx["owner"].asked == [] and await _rows(ctx, alone) == []


async def test_a_run_booked_after_the_decision_was_made_stops_it(auto):  # noqa: F811
    """The run ended and was recorded before the decision, but its volume was booked after it.

    A row stored unbooked keeps its creation time when a later pass books it."""
    ctx = auto
    await _budget(ctx, "2500")
    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    run = await Run(ctx, first).start()
    await run.metered(450)
    assert (await run.record())["water_reservation"]["status"] == "settled"
    async with ctx["admin"].transaction():
        await ctx["admin"].execute("SET LOCAL session_replication_role = replica")
        for table in ("as_applied_irrigation_runs", "irrigation_water_ledger_reconciliations"):
            await ctx["admin"].execute(
                f"UPDATE {table} SET created_at = created_at - interval '4 minutes'"
                " WHERE tenant_id = $1",
                ctx["tenant"],
            )
    between = (datetime.now(UTC) - 2 * MINUTE).isoformat()  # ended -5, recorded -4, booked now
    assert await _refused(ctx, ctx["owner"].authorize(ctx["f1"], decided_at=between)) == STALE


async def test_the_platforms_own_balance_does_not_free_the_field(auto):  # noqa: F811
    """Two checks refuse this dose; the test fails only when both are gone."""
    ctx = auto
    await _budget(ctx, "2500")
    from api.water_ledger_auto import _LEGACY_AS_APPLIED_DECISIONS

    first = ctx["owner"].authorize(ctx["f1"])
    await _execute(ctx, first)
    await (await Run(ctx, first).start()).record()  # unmeasured
    await _state_balance(ctx, "f1")
    for decision in sorted(_LEGACY_AS_APPLIED_DECISIONS):
        await ctx["admin"].execute(
            "UPDATE water_ledger SET decision=$2 WHERE field_id=$1", ctx["f1"], decision
        )
        assert await _refused(ctx, ctx["owner"].authorize(ctx["f1"])) == UNBOOKED, decision


async def test_a_zero_the_meter_did_not_prove_is_still_a_dose(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    # the second window starts after the first ends, so only the unproven zero can refuse it
    ends, starts = ((datetime.now(UTC) + hours * HOUR).isoformat() for hours in (2, 3))
    first = ctx["owner"].authorize(ctx["f1"], planned_end=ends)
    second = ctx["owner"].authorize(ctx["f1"], planned_start=starts)
    await _execute(ctx, first)
    run = await Run(ctx, first).start()
    await _flow(run, *((minute, 0.0) for minute in range(16)))
    out = await run.record()
    assert (out["volume_quality"], out["water_reservation"]["status"]) == (
        "derived_flow_time",
        "zero_use_not_proven",
    )
    assert await _refused(ctx, second) == STALE


async def test_a_field_taken_off_its_well_keeps_the_held_reservation_in_charge(auto):  # noqa: F811
    """The water was held while the field drew on the well; the assignment is then ended."""
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])

    async def lost(_payload):
        raise HTTPException(503, detail="lost")

    ctx["owner"].before = lost
    await _refused(ctx, authorization)
    ctx["owner"].before = None
    held = await _rows(ctx, authorization)
    assert len(held) == 2
    asked = len(ctx["owner"].asked)
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET status='retired' WHERE tenant_id=$1 AND field_id=$2",
        ctx["tenant"],
        ctx["f1"],
    )
    assert await _refused(ctx, authorization) == (409, "AQUIFER_SOURCE_CHANGED_SINCE_RESERVATION")
    assert len(ctx["owner"].asked) == asked and await _rows(ctx, authorization) == held


async def test_one_proven_refusal_beside_an_unproven_publish_keeps_the_water(auto):  # noqa: F811
    """The second OPEN failed to publish without the reason that proves it never left."""
    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start("device_rejected", close=False)
    await run.command("open", run.opened, "publish_failed")
    said = await _refused(ctx, ctx["owner"].authorize(ctx["f2"]))
    assert said == (409, "PERIOD_VOLUME_EXCEEDED")  # this sweeps what is proven unrun
    assert await _states(ctx, authorization) == KEPT


@pytest.mark.parametrize("by", ["plan", "request"])
async def test_any_opening_on_record_keeps_the_water(auto, by):  # noqa: F811
    ctx = auto
    await _budget(ctx, "1000")
    from api.irrigation_automatic_reservation import return_unsent_water

    authorization = await _dispatched(ctx)
    plan = ctx["owner"].plans[authorization]
    request = ctx["owner"].requests[authorization]["id"]
    named = {"execution_plan_id": plan["execution_plan_id"]} if by == "plan" else {}
    await ctx["admin"].execute(
        "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
        " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline)"
        " VALUES ($1, 'valve-1', 'open_valve', $2::jsonb, 'x', 'decision_dispatch', $3,"
        " 'published', now(), now(), now() + interval '2 minutes')",
        ctx["tenant"],
        json.dumps(named),
        request if by == "request" else "cmd-an-earlier-attempt",
    )
    state = {
        **plan,
        "execution_request": {
            "execution_request_id": request,
            "state": "failed",
            "receipt": {
                "status": "failed",
                "nothing_sent": True,
                "age_s": 3600,
                "reason": "refused",
            },
        },
    }
    say = dict(authorization_id=authorization, plan_id=plan["execution_plan_id"], state=state)
    assert await return_unsent_water(_user(ctx), **say) == []
    assert await _states(ctx, authorization) == KEPT
    # control: without any row the same statement does return the water
    await ctx["admin"].execute("DELETE FROM device_commands_log WHERE tenant_id=$1", ctx["tenant"])
    assert len(await return_unsent_water(_user(ctx), **say)) == 2


async def test_an_opening_recorded_while_the_water_is_asked_back_keeps_it(auto):  # noqa: F811
    """Whoever holds the authorization is waited for, and what they wrote is read afterwards."""
    from api.irrigation_automatic_reservation import _lock_authorization, return_unsent_water

    ctx = auto
    await _budget(ctx, "1000")
    authorization = await _dispatched(ctx)
    plan = ctx["owner"].plans[authorization]
    request = ctx["owner"].requests[authorization]["id"]
    receipt = {"status": "failed", "nothing_sent": True, "age_s": 3600, "reason": "refused"}
    said = {"execution_request_id": request, "state": "failed", "receipt": receipt}
    say = dict(authorization_id=authorization, plan_id=plan["execution_plan_id"])
    async with ctx["admin"].transaction():
        await _lock_authorization(ctx["admin"], ctx["tenant"], authorization)
        await ctx["admin"].execute(
            "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
            " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline)"
            " VALUES ($1, 'valve-1', 'open_valve', '{}', 'x', 'decision_dispatch', $2,"
            " 'published', now(), now(), now() + interval '2 minutes')",
            ctx["tenant"],
            request,
        )
        asked = asyncio.create_task(
            return_unsent_water(_user(ctx), **say, state={**plan, "execution_request": said})
        )
        await _until_waiting(asked)
    assert await asked == []
    assert await _states(ctx, authorization) == KEPT


async def _unreserved_run(ctx, monkeypatch, state):
    monkeypatch.setenv(FLAG, "false")
    run = await Run(ctx, await _dispatched(ctx)).start(state, close=False)
    monkeypatch.setenv(FLAG, "true")
    return run


async def test_an_unreserved_command_that_never_opened_is_no_use(auto, monkeypatch):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    run = await _unreserved_run(ctx, monkeypatch, "device_rejected")
    assert "water_reservation" not in await run.record()


async def test_with_the_flag_off_an_unreserved_run_stays_unsaid(auto, monkeypatch):  # noqa: F811
    """Another reservation of the tenant exists, so settlement still runs; this run made none."""
    ctx = auto
    await _budget(ctx, "2500")
    await _dispatched(ctx, "f2")
    monkeypatch.setenv(FLAG, "false")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    assert "water_reservation" not in await run.record()
    monkeypatch.setenv(FLAG, "true")
    assert (await run.record())["water_reservation"]["status"] == "use_unbooked_no_live_reservation"


async def test_an_estimate_settles_nothing(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    from api import irrigation_automatic_reservation as mod
    from api.platform_runtime import tenant_connection

    authorization = await _dispatched(ctx)
    plan = ctx["owner"].plans[authorization]
    async with tenant_connection(_user(ctx)) as conn:
        out = await mod._settle(
            conn,
            tenant_id=str(ctx["tenant"]),
            dispatch_authorization_id=authorization,
            field_id=ctx["f1"],
            season_id="season-1",
            planned_start=datetime.fromisoformat(plan["planned_start"]),
            planned_end=datetime.fromisoformat(plan["planned_end"]),
            opened=True,
            reconciliation={"applied_volume_m3": 100, "status": "reconciled", "truth": {}},
            quality="provisional_planned",
        )
    assert out["status"] == "provisional_unconfirmed", out


async def test_two_hydraulic_targets_refuse_by_name(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    await ctx["admin"].execute(
        "INSERT INTO irrigation_target_bindings (tenant_id, project_id, terminal_node_id,"
        " target_type, target_id, target_version_id, valid_from, valid_to)"
        " SELECT tenant_id, project_id, terminal_node_id, target_type, target_id, 'v-other',"
        " now() - interval '2 days', now() + interval '2 days' FROM irrigation_target_bindings"
        " WHERE tenant_id=$1 AND target_id=$2",
        ctx["tenant"],
        ctx["f1"],
    )
    authorization = ctx["owner"].authorize(ctx["f1"])
    assert await _refused(ctx, authorization) == (
        409,
        "AQUIFER_AUTOMATIC_HYDRAULIC_TARGET_AMBIGUOUS",
    )
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_a_declared_budget_authorizes_no_opening(auto):  # noqa: F811
    ctx = auto
    await _insert_budget(
        ctx["app"],
        ctx,
        share="2500",
        aquifer=SYNTHETIC,
        authority=DECLARED,
        valid_from=ctx["period"][0],
        valid_to=ctx["period"][1],
        period=ctx["period"],
    )
    authorization = ctx["owner"].authorize(ctx["f1"])
    said = await _refused(ctx, authorization)
    assert said[0] == 409 and ctx["owner"].asked == [] and await _rows(ctx, authorization) == []
    assert said[1] == "AQUIFER_APPROVED_BUDGET_REQUIRED"


async def test_an_overrun_returns_nothing(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(700)
    water = (await run.record())["water_reservation"]
    assert Decimal(water["released_unused_m3"]) == 0 and Decimal(water["overrun_m3"]) > 99


async def test_a_refusal_after_the_run_was_settled_changes_nothing(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await run.metered(450)
    await run.record()
    before = await _rows(ctx, authorization)
    from api import irrigation_automatic_reservation as mod

    held = SimpleNamespace(
        tenant_id=str(ctx["tenant"]),
        dispatch_authorization_id=authorization,
        attempt_id=UUID(int=7),
        window_ends_at=datetime.now(UTC).replace(year=2099),
        execution_plan_id=ctx["owner"].plans[authorization]["execution_plan_id"],
    )
    count = "SELECT count(*) FROM irrigation_resource_reservation_events WHERE tenant_id=$1"
    events = await ctx["admin"].fetchval(count, ctx["tenant"])
    await mod._after_refusal(held, HTTPException(409, detail={"detail": "nope"}), user=_user(ctx))
    assert await _rows(ctx, authorization) == before
    assert await ctx["admin"].fetchval(count, ctx["tenant"]) == events


async def test_a_field_that_left_its_well_for_none_is_still_flagged(auto):  # noqa: F811
    ctx = auto
    await _budget(ctx, "2500")
    authorization = await _dispatched(ctx)
    run = await Run(ctx, authorization).start()
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET valid_to = $3 WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
        run.opened - 2 * MINUTE,
    )
    await run.metered(450)
    water = (await run.record())["water_reservation"]
    assert (water["status"], water["drawn_from_aquifers"]) == ("held_source_changed", [])
    (event,) = await _flag_events(ctx, authorization)
    assert (event["aquifer_id"], event["measured_m3"]) == (None, "450.0")


async def test_use_settled_on_its_own_well_leaves_the_other_aquifer_whole(auto):  # noqa: F811
    """The planned 600 stood on another aquifer until the wrong assignment was put right."""
    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await _reassign(ctx, run.opened - 2 * MINUTE)
    assert (await run.record())["water_reservation"]["status"] == "held_source_changed"
    assert 399 < (await _balance(ctx, "other"))[2] <= 400
    await ctx["admin"].execute(
        "DELETE FROM field_irrigation_source_assignments WHERE tenant_id = $1 AND field_id = $2 AND water_source_id = $3",
        ctx["tenant"],
        ctx["f1"],
        ctx["other_source"],
    )
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET valid_to = NULL WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
    )
    await run.metered(450)
    assert (await run.record())["water_reservation"]["status"] == "settled"
    assert (await _balance(ctx))[0] == 450
    assert (await _balance(ctx, "other"))[2] == 1000


async def test_use_counts_in_its_own_period_alone(auto):  # noqa: F811
    from api.irrigation_automatic_reservation import unbooked_automatic_use_m3

    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await _reassign(ctx, run.opened - 2 * MINUTE)
    await run.metered(450)
    await run.record()
    day, (start, end) = 24 * HOUR, ctx["period"]
    async with ctx["app"].transaction():
        await _scope(ctx["app"], ctx["tenant"])
        found = [
            await unbooked_automatic_use_m3(
                ctx["app"],
                tenant_id=str(ctx["tenant"]),
                shared_resource_id=OTHER_AQUIFER,
                period_start=a,
                period_end=b,
            )
            for a, b in ((start - day, start), (start, end), (end, end + day))
        ]
    assert found == [0, 450, 0]


async def test_an_unreserved_run_counts_in_its_own_period_alone(auto, monkeypatch):  # noqa: F811
    from api.irrigation_automatic_reservation import unbooked_automatic_use_m3

    ctx = auto
    await _budget(ctx, "2500")
    run = await _unreserved(ctx, monkeypatch, 800)
    await run.record()
    day, (start, end) = 24 * HOUR, ctx["period"]
    async with ctx["app"].transaction():
        await _scope(ctx["app"], ctx["tenant"])
        ref = await ctx["app"].fetchval(
            "SELECT shared_resource_ref FROM irrigation_water_allocations WHERE budget_kind IS NOT NULL LIMIT 1"
        )
        found = [
            await unbooked_automatic_use_m3(
                ctx["app"],
                tenant_id=str(ctx["tenant"]),
                shared_resource_id=ref,
                period_start=a,
                period_end=b,
            )
            for a, b in ((start - day, start), (start, end), (end, end + day))
        ]
    assert found == [0, 800, 0]


async def test_a_settlement_waits_for_the_same_authorization(auto):  # noqa: F811
    """The settlement decides on what the other transaction left, not on what it read before."""
    from api.irrigation_automatic_reservation import _cancel_group, _lock_authorization

    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    async with ctx["admin"].transaction():
        await _scope(ctx["admin"], ctx["tenant"])
        await _lock_authorization(ctx["admin"], str(ctx["tenant"]), run.authorization)
        settling = asyncio.create_task(run.record())
        await _until_waiting(settling)
        released = await _cancel_group(
            ctx["admin"],
            tenant_id=str(ctx["tenant"]),
            dispatch_authorization_id=run.authorization,
            reason="test",
        )
        assert len(released) == 2
    out = (await settling)["water_reservation"]
    assert out["status"] == "use_unbooked_no_live_reservation"
    assert float(out["volume_m3"]) == 450


async def test_an_assignment_that_had_ended_does_not_silence_the_graph(auto, monkeypatch):  # noqa: F811
    """No assignment was in force while the valve was open: the well of the season's graph is charged."""
    ctx = auto
    await _budget(ctx, "1000")
    await _well_graph(ctx)
    run = await _unreserved(ctx, monkeypatch, 800)
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET valid_to = $3 WHERE tenant_id = $1 AND field_id = $2",
        ctx["tenant"],
        ctx["f1"],
        run.opened - HOUR,
    )
    assert (await run.record())["water_reservation"]["counted_on_aquifers"]
    assert (await _balance(ctx))[2] == 200


async def test_a_refused_attempt_does_not_prove_its_own_valve(auto):  # noqa: F811
    """The answer for valve-1 was lost, so its water stays; the owner refused valve-2 beside it."""
    ctx = auto
    await _budget(ctx, "2500")
    authorization = ctx["owner"].authorize(ctx["f1"])
    await _owner_says(ctx, 504, "lost")
    assert (await _refused(ctx, authorization, key="A"))[0] == 503
    await _owner_says(ctx, 409, {"detail": "target_mismatch"})
    assert await _refused(ctx, authorization, key="B", target_id="valve-2") == (
        409,
        "target_mismatch",
    )
    assert await _states(ctx, authorization) == KEPT
    assert await _preopen(ctx, authorization) is None
    assert await _preopen(ctx, authorization, device_id="valve-2") == (
        "automatic_well_reservation_not_for_this_opening"
    )


# ── one lock per field for its water sources (v353, ADR-0067) ───────────────────────────────────
async def _well_uncommitted(ctx, writer, field):
    await writer.execute(
        "INSERT INTO field_irrigation_source_assignments"
        " (tenant_id, field_id, water_source_id, valid_from) VALUES ($1, $2, $3, $4)",
        ctx["tenant"],
        ctx[field],
        ctx["source"],
        datetime.now(UTC) - HOUR,
    )


async def test_an_opening_without_water_waits_for_a_well_not_yet_committed(auto):  # noqa: F811
    ctx, writer = auto, auto["peer"]
    await _budget(ctx, "2500")
    await _scope(writer, ctx["tenant"])
    authorization = ctx["owner"].authorize(ctx["dry"])
    # Held past the short wait: refused by its own name, and decision-service is not blamed.
    async with writer.transaction():
        await _well_uncommitted(ctx, writer, "dry")
        held = await asyncio.wait_for(_refused(ctx, authorization), 10)
        assert held == (503, "AQUIFER_FIELD_SOURCE_BEING_CHANGED")
        assert ctx["owner"].asked == []
        opening = asyncio.create_task(_refused(ctx, authorization))
        await _until_waiting(opening)
    # The field is on a well now. The gate was not asked for one, so this try reserves nothing.
    changed = await asyncio.wait_for(opening, 20)
    assert changed == (503, "AQUIFER_FIELD_SOURCE_BEING_CHANGED")
    # The next one asks it, and this field has no hydraulic path to charge.
    unbound = (409, "AQUIFER_AUTOMATIC_HYDRAULIC_TARGET_UNBOUND")
    assert await _refused(ctx, authorization) == unbound
    assert ctx["owner"].asked == [] and await _rows(ctx, authorization) == []


async def test_an_opening_asks_the_gate_once_and_before_the_fields_lock(  # noqa: F811
    auto,  # noqa: F811
    monkeypatch,
):
    ctx = auto
    await _budget(ctx, "2500")
    free = _gate_that_looks(monkeypatch, ctx, ctx["f1"])
    out = await _execute(ctx, ctx["owner"].authorize(ctx["f1"]))
    assert out["water_reservation"]["reused"] is False
    assert free == [True]


async def test_an_opening_over_two_fields_locks_both_in_one_order(auto):  # noqa: F811
    from api.irrigation_source_binding import lock_field_water_sources

    ctx, peer = auto, auto["peer"]
    await _budget(ctx, "2500")
    await _zone(ctx, "north", ctx["f1"])
    await _zone(ctx, "south", ctx["f2"])
    first, second = sorted((ctx["f1"], ctx["f2"]))
    authorization = ctx["owner"].authorize(None, target_zone_ids=["north", "south"])
    async with peer.transaction():
        await lock_field_water_sources(peer, ctx["tenant"], second)
        held = await asyncio.wait_for(_refused(ctx, authorization), 10)
        assert held == (503, "AQUIFER_FIELD_SOURCE_BEING_CHANGED")
    async with peer.transaction():
        await lock_field_water_sources(peer, ctx["tenant"], first)
        opening = asyncio.create_task(_refused(ctx, authorization))
        await _until_waiting(opening)
        # It waits for the first, so it does not hold the second yet.
        await lock_field_water_sources(peer, ctx["tenant"], second, wait=False)
    assert await asyncio.wait_for(opening, 20) == (409, "AQUIFER_TARGET_FIELD_AMBIGUOUS")


async def test_recording_a_run_never_waits_for_a_change_of_the_source(auto):  # noqa: F811
    from api.irrigation_source_binding import lock_field_water_sources

    ctx = auto
    await _budget(ctx, "2500")
    run = await Run(ctx, await _dispatched(ctx)).start()
    await run.metered(450)
    async with ctx["peer"].transaction():
        await lock_field_water_sources(ctx["peer"], ctx["tenant"], ctx["f1"])
        settled = (await run.record())["water_reservation"]
    assert settled["status"] == "settled"
    assert (await _balance(ctx))[0] == 450
