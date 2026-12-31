"""DECISION-01 (owner, 2026-12-23) — manual irrigation reserves and settles water, live PostgreSQL.

Drives the REAL manual-execution routes (called in-process, as the unit tests do) over the REAL
tables as a NOSUPERUSER/NOBYPASSRLS role: approve reserves through ``reserve_authoritative_intent``
(the automatic path's authority), start activates the reservation, confirm settles through
``settle_aquifer_reservation`` (v298 books the proven use), cancel releases it. Only the decision
service's plan read is replaced (it is a separate service); every write is the platform's own.

Every budget is an ``approved`` row with ``cert-fixture:`` references written by a temporary
approver login (v296), as in ``test_aquifer_budget_live_pg.py``: it exercises the approved code
path and is not evidence of any real aquifer share. No field measurement is certified here.

Requires (env): TEST_DATABASE_URL (restricted app role), TEST_DATABASE_ADMIN_URL (owner DSN,
seeding only), migrations through v298 applied. AQUIFER_BUDGET_CERTIFICATION_REQUIRED=1 turns
every skip into a failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_aquifer_budget_live_pg import (
    _drop_approver_login,
    _insert_budget,
    _provision_approver_login,
    _scope,
    _seed_governed_path,
    _seed_tenant,
    _skip_or_fail,
    _with_credentials,
)

pytestmark = pytest.mark.integration

try:
    import asyncpg
except ImportError:  # pragma: no cover - driver presence is environment-dependent
    asyncpg = None

APP_DSN = os.getenv("TEST_DATABASE_URL", "").strip()
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "").strip() or APP_DSN
HOUR = timedelta(hours=1)
AQUIFER = "cert-fixture:aquifer-manual"
AUTHORITY = "cert-fixture:no-real-authority"


@pytest.fixture
async def manual_live(monkeypatch):
    if asyncpg is None:
        _skip_or_fail("asyncpg not installed")
    if not APP_DSN:
        _skip_or_fail("TEST_DATABASE_URL unset")
    try:
        app = await asyncpg.connect(APP_DSN, statement_cache_size=0)
        peer = await asyncpg.connect(APP_DSN, statement_cache_size=0)
    except Exception as exc:  # noqa: BLE001
        _skip_or_fail(f"PostgreSQL unavailable: {type(exc).__name__}")
        return
    flags = await app.fetchrow(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if flags is None or flags["rolsuper"] or flags["rolbypassrls"]:
        await app.close()
        await peer.close()
        _skip_or_fail("connect as a NOSUPERUSER/NOBYPASSRLS app role to certify RLS")
    if not await app.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='trg_aquifer_reservation_settlement')"
    ):
        await app.close()
        await peer.close()
        _skip_or_fail("trg_aquifer_reservation_settlement absent — migrate to v298 first")
    monkeypatch.delenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", raising=False)
    admin = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    login = f"manual_approver_{uuid4().hex[:12]}"
    dbname = await admin.fetchval("SELECT current_database()")
    approver = None
    pool = None
    try:
        password = await _provision_approver_login(admin, login, dbname)
        approver = await asyncpg.connect(
            _with_credentials(ADMIN_DSN, login, password), statement_cache_size=0
        )
        ctx = await _seed_tenant(admin, uuid4())
        ctx["app"], ctx["peer"], ctx["admin"], ctx["approver"] = app, peer, admin, approver
        pool = await asyncpg.create_pool(APP_DSN, min_size=2, max_size=4, statement_cache_size=0)
        ctx["pool"] = pool
        # A second valve on the same well source: f2 does not contend with f1 for a valve, only
        # for the aquifer share.
        ctx["nv2"] = uuid4()
        await admin.execute(
            "INSERT INTO irrigation_hydraulic_nodes (id, tenant_id, project_id, node_type, "
            "elevation_m) VALUES ($1,$2,$3,'valve',0)",
            ctx["nv2"],
            ctx["tenant"],
            ctx["project"],
        )
        await _seed_governed_path(ctx, ("field", ctx["f1"]))
        await _seed_governed_path(ctx, ("field", ctx["f2"]), terminal="nv2")
        now = datetime.now(UTC).replace(microsecond=0)
        ctx["period"] = (now - 2 * HOUR, now + 22 * HOUR)
        ctx["now"] = now
        yield ctx
    finally:
        if approver is not None:
            await approver.close()
        await _drop_approver_login(admin, login, dbname)
        if pool is not None:
            await pool.close()
        await admin.close()
        await app.close()
        await peer.close()


async def _budget(ctx, share: str) -> None:
    await _insert_budget(
        ctx["app"],
        ctx,
        share=share,
        kind="approved",
        aquifer=AQUIFER,
        authority=AUTHORITY,
        valid_from=ctx["period"][0],
        valid_to=ctx["period"][1] + timedelta(days=1),
        period=ctx["period"],
    )


async def _execution(
    ctx,
    field_key: str,
    *,
    volume: str = "600",
    state: str = "recommended",
    mode: str = "manual_measured",
    nominal_flow: str | None = None,
    valid_until: datetime | None = None,
) -> str:
    """One authoritative manual plan and its execution, seeded as the owner writes them."""
    admin, tenant = ctx["admin"], ctx["tenant"]
    plan = f"xplan-{uuid4()}"
    plan_digest = uuid4().hex + uuid4().hex
    valid_from, valid_until = ctx["now"] - HOUR, valid_until or ctx["now"] + 5 * HOUR
    await admin.execute(
        """INSERT INTO irrigation_manual_execution_sources (
               tenant_id, execution_plan_id, decision_id, review_id, candidate_lineage_id,
               field_id, season_id, system_id, target_depth_mm, target_volume_m3,
               nominal_flow_m3_h, valid_from, valid_until, water_truth_digest, plan_digest,
               source_payload, created_by)
           VALUES ($1,$2,$3,'rev','lin',$4,'season-1','sys-1',20,$5::numeric,$6::numeric,
                   $7,$8,$9,$10,'{}'::jsonb,'u-planner')""",
        tenant,
        plan,
        f"dec-{plan}",
        ctx[field_key],
        volume,
        nominal_flow,
        valid_from,
        valid_until,
        "e" * 64,
        plan_digest,
    )
    execution_id = str(uuid4())
    await admin.execute(
        """INSERT INTO irrigation_manual_executions (
               execution_id, tenant_id, field_id, season_id, system_id, recommendation_id,
               recommendation_digest, decision_id, execution_plan_id, plan_digest,
               water_truth_digest, execution_mode, state, target_depth_mm, target_volume_m3,
               nominal_flow_m3_h, valid_from, valid_until, idempotency_key, created_by,
               approved_at)
           VALUES ($1::uuid,$2,$3,'season-1','sys-1',$4,$5,$6,$4,$5,$7,$8,$9,20,$10::numeric,
                   $11::numeric,$12,$13,$14,'u-planner',
                   CASE WHEN $9 = 'approved' THEN now() END)""",
        execution_id,
        tenant,
        ctx[field_key],
        plan,
        plan_digest,
        f"dec-{plan}",
        "e" * 64,
        mode,
        state,
        volume,
        nominal_flow,
        valid_from,
        valid_until,
        f"idem-{execution_id}",
    )
    return execution_id


def _install(monkeypatch, ctx):
    """Route the real endpoints to the restricted connections; fake only the plan read."""
    from api.routers import irrigation_engineering as route

    one_at_a_time = asyncio.Lock()  # of the plan reads, which share the admin's connection

    async def plan_state(plan_id, *, tenant_id=None):
        if ctx.get("plan_service_down"):
            raise TimeoutError("decision-service unreachable")
        async with one_at_a_time:
            await _scope(ctx["admin"], ctx["tenant"])
            row = await ctx["admin"].fetchrow(
                "SELECT * FROM irrigation_manual_executions WHERE execution_plan_id=$1", plan_id
            )
        return {
            "status": "ok",
            "authoritative": True,
            "execution_plan_id": plan_id,
            "decision_id": row["decision_id"],
            "plan_digest": row["plan_digest"],
            "review_state": "approved",
            "decision_value_digest": "d" * 64,
            "current_decision_value_digest": "d" * 64,
            "bound": True,
            "operation_type": "manual_irrigation",
            "plan_state": "planned",
            "planned_start": row["valid_from"].isoformat(),
            "planned_end": row["valid_until"].isoformat(),
            "advice_check": {"refusal": None, "question": None},
            **ctx.get("plan_changes", {}),
        }

    # The real tenant_connection (api.platform_runtime) on a pool of the restricted role:
    # concurrent requests get distinct connections, exactly as in the service.
    from api import platform_runtime

    monkeypatch.setattr(platform_runtime, "_DB_POOL", ctx["pool"])
    monkeypatch.setattr(route, "get_execution_plan_state", plan_state)
    return route


def _user(ctx, name="u-operator"):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=name, tenant_id=str(ctx["tenant"]), role=UserRole.MANAGER, name_ar="u"
    )


async def _transition(route, ctx, execution_id, target, user=None, **extra):
    req = route.ManualExecutionTransitionRequest(target_state=target, **extra)
    return await route.transition_manual_execution_endpoint(
        execution_id, req, user=user or _user(ctx)
    )


async def _confirm(route, ctx, execution_id, *, meter: str | None, **extra):
    base = {
        "started_at": ctx["now"] - 10 * timedelta(minutes=1),
        "stopped_at": ctx["now"] - 5 * timedelta(minutes=1),
        "completion_ratio": 1,
        "deviation_reason": "synthetic certification volume",
    }
    if meter is not None:
        base.update(meter_start_m3=100, meter_end_m3=100 + float(meter))
    base.update(extra)
    req = route.ManualExecutionConfirmRequest(
        confirmation=route.ManualExecutionConfirmation(**base)
    )
    return await route.confirm_manual_execution(execution_id, req, user=_user(ctx))


async def _reservations(ctx, execution_id):
    await _scope(ctx["admin"], ctx["tenant"])
    return await ctx["admin"].fetch(
        "SELECT reservation_id, state, aquifer_settled_proven_m3 FROM "
        "irrigation_resource_reservations WHERE tenant_id=$1 AND execution_ref_type="
        "'manual_execution' AND execution_ref_id=$2 ORDER BY reservation_id",
        ctx["tenant"],
        execution_id,
    )


async def _row(ctx, execution_id):
    return await ctx["admin"].fetchrow(
        "SELECT * FROM irrigation_manual_executions WHERE execution_id=$1::uuid", execution_id
    )


async def _events(ctx, execution_id):
    rows = await ctx["admin"].fetch(
        "SELECT to_state, payload FROM irrigation_manual_execution_events "
        "WHERE execution_id=$1::uuid ORDER BY occurred_at, event_id",
        execution_id,
    )
    return [(r["to_state"], json.loads(r["payload"])) for r in rows]


async def _balance(ctx, field_key="f2"):
    """The next planning read of the aquifer share — the view the MPC decision is capped by."""
    from api.irrigation_source_binding import approved_aquifer_plan_budget

    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        plan = await approved_aquifer_plan_budget(
            app,
            tenant_id=str(ctx["tenant"]),
            field_id=ctx[field_key],
            start=ctx["now"] + 6 * HOUR,
            end=ctx["now"] + 7 * HOUR,
        )
    assert plan is not None
    (period,) = plan.periods
    return period.used_m3, period.unsettled_reserved_m3, plan.remaining_m3


async def _approved_and_started(route, ctx, field_key="f1", **kw):
    execution_id = await _execution(ctx, field_key, **kw)
    await _transition(route, ctx, execution_id, "approved")
    await _transition(route, ctx, execution_id, "started")
    await _transition(route, ctx, execution_id, "stopped")
    return execution_id


# ── ADR-0052: who may approve ─────────────────────────────────────────────────────────────────
async def test_an_enforced_specialist_approval_needs_the_grant_and_another_person(
    manual_live, monkeypatch
):
    """In the approval's own transaction: a refusal reserves no water and leaves no event."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")  # recorded by u-planner
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")

    async def grant(who, specialty, action="grant"):
        async with ctx["admin"].transaction():
            for key, value in (
                ("app.current_tenant", str(ctx["tenant"])),
                ("app.current_user_id", "u-owner"),
                ("app.current_role", "owner"),
            ):
                await ctx["admin"].execute("SELECT set_config($1, $2, true)", key, value)
            await ctx["admin"].execute(
                "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                " actor_user_id, reason) VALUES ($1,$2,$3,$4,'u-owner','synthetic certification')",
                ctx["tenant"],
                who,
                specialty,
                action,
            )

    await grant("u-planner", "irrigation")
    await grant("u-soil", "soil")
    await grant("u-former", "irrigation")
    await grant("u-former", "irrigation", "revoke")
    await grant("u-irrigator", "irrigation")
    for who, code in (
        ("u-operator", "specialty_required"),
        ("u-soil", "specialty_required"),
        ("u-former", "specialty_required"),
        ("u-planner", "sod_self_approval_refused"),
    ):
        with pytest.raises(route.HTTPException) as refused:
            await _transition(route, ctx, execution_id, "approved", user=_user(ctx, who))
        assert refused.value.status_code == 403
        assert refused.value.detail["error"] == code, who
    assert (await _row(ctx, execution_id))["state"] == "recommended"
    assert not await _reservations(ctx, execution_id) and not await _events(ctx, execution_id)

    await _transition(route, ctx, execution_id, "approved", user=_user(ctx, "u-irrigator"))
    assert (await _row(ctx, execution_id))["state"] == "approved"
    # Starting the approved work is not an approval: the operator needs no specialty.
    await _transition(route, ctx, execution_id, "started")


# ── reserve → start ───────────────────────────────────────────────────────────────────────────
async def test_approval_reserves_through_the_governed_authority_and_start_activates(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")

    approved = await _transition(route, ctx, execution_id, "approved")
    reservation = approved["water_reservation"]
    assert reservation["aquifer_budget_digest_source"] == "read_at_reservation"
    rows = await _reservations(ctx, execution_id)
    assert len(rows) == 2 and {r["state"] for r in rows} == {"reserved"}
    used, unsettled, remaining = await _balance(ctx)
    assert used == 0 and Decimal("600") <= unsettled < Decimal("600.01")
    assert remaining == Decimal("2500") - unsettled

    started = await _transition(route, ctx, execution_id, "started")
    assert started["water_reservation"]["aquifer_reservation_id"] in {
        str(r["reservation_id"]) for r in rows
    }
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"active"}
    states = [state for state, _ in await _events(ctx, execution_id)]
    assert states == ["approved", "started"]
    # The approval event names what was reserved, under which budget digest.
    assert (await _events(ctx, execution_id))[0][1]["water_reservation"] == reservation


async def test_a_well_field_start_without_a_reservation_is_refused_and_writes_nothing(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1", state="approved")  # approved before DECISION-01
    before = dict(await _row(ctx, execution_id))
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "started")
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "AQUIFER_MANUAL_RESERVATION_REQUIRED",
    )
    assert dict(await _row(ctx, execution_id)) == before
    assert await _reservations(ctx, execution_id) == []
    assert await _events(ctx, execution_id) == []

    # The documented emergency exception starts it, and says so on the start event.
    out = await _transition(
        route, ctx, execution_id, "started", emergency_reason="frost protection, pump on site"
    )
    assert out["water_reservation"]["exception"] == "AQUIFER_EMERGENCY_UNRESERVED_START"
    await _transition(route, ctx, execution_id, "stopped")
    confirmed = await _confirm(route, ctx, execution_id, meter="300")
    settlement = confirmed.aquifer_settlement
    assert settlement["status"] == "exception_unreserved_pending_reconciliation"
    assert settlement["volume_m3"] == "300.0" and settlement["volume_basis"] == "measured"
    assert (await _events(ctx, execution_id))[-1][1]["aquifer_settlement"] == settlement


# ── contention ────────────────────────────────────────────────────────────────────────────────
async def test_two_concurrent_approvals_compete_for_one_aquifer_share(manual_live, monkeypatch):
    """Each 600 m³ fits the 1000 m³ share alone; together they do not. Exactly one wins."""
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "1000")
    first = await _execution(ctx, "f1")
    second = await _execution(ctx, "f2")

    results = await asyncio.gather(
        _transition(route, ctx, first, "approved"),
        _transition(route, ctx, second, "approved", user=_user(ctx, "u-peer")),
        return_exceptions=True,
    )
    won = [r for r in results if isinstance(r, dict)]
    lost = [r for r in results if isinstance(r, HTTPException)]
    assert len(won) == 1 and len(lost) == 1, results
    assert (lost[0].status_code, lost[0].detail) == (409, "PERIOD_VOLUME_EXCEEDED")
    loser = second if won[0]["execution_id"] == first else first
    assert (await _row(ctx, loser))["state"] == "recommended"
    assert await _reservations(ctx, loser) == []
    _, unsettled, remaining = await _balance(ctx)
    assert Decimal("600") <= unsettled < Decimal("600.01")
    assert remaining == Decimal("1000") - unsettled


# ── settlement ────────────────────────────────────────────────────────────────────────────────
async def test_settling_less_than_reserved_books_the_use_and_releases_the_remainder(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)

    result = await _confirm(route, ctx, execution_id, meter="400")
    settlement = result.aquifer_settlement
    assert settlement["status"] == "settled" and settlement["flags"] == []
    assert Decimal(settlement["proven_m3"]) == Decimal("400")
    assert Decimal("200") <= Decimal(settlement["released_unused_m3"]) < Decimal("200.01")
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"released"}
    # The next decision's read sees 400 m³ used and nothing still reserved.
    assert await _balance(ctx) == (Decimal("400"), Decimal("0"), Decimal("2100"))
    assert (await _row(ctx, execution_id))["state"] == "confirmed"
    assert (await _events(ctx, execution_id))[-1][1]["aquifer_settlement"] == settlement


async def test_settling_exactly_the_reserved_volume_releases_nothing_extra(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    started = await _transition(route, ctx, execution_id, "started")
    await _transition(route, ctx, execution_id, "stopped")
    reserved = started["water_reservation"]["reserved_m3"]

    settlement = (await _confirm(route, ctx, execution_id, meter=reserved)).aquifer_settlement
    assert settlement["status"] == "settled" and settlement["flags"] == []
    assert Decimal(settlement["released_unused_m3"]) == Decimal(settlement["overrun_m3"]) == 0
    used, unsettled, _ = await _balance(ctx)
    assert (used, unsettled) == (Decimal(reserved), Decimal("0"))


async def test_use_above_the_reservation_is_booked_in_full_and_flagged(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)

    settlement = (await _confirm(route, ctx, execution_id, meter="700")).aquifer_settlement
    assert settlement["status"] == "settled"
    assert settlement["flags"] == ["MANUAL_USE_EXCEEDED_RESERVATION"]
    assert Decimal("99.99") < Decimal(settlement["overrun_m3"]) <= Decimal("100")
    assert await _balance(ctx) == (Decimal("700"), Decimal("0"), Decimal("1800"))


async def test_use_above_the_share_is_recorded_flagged_and_keeps_the_reservation_counted(
    manual_live, monkeypatch
):
    """v170 refuses booking 700 m³ against a 650 m³ share. The truth is not shrunk to fit."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "650")
    execution_id = await _approved_and_started(route, ctx)

    result = await _confirm(route, ctx, execution_id, meter="700")
    settlement = result.aquifer_settlement
    assert settlement["status"] == "pending_share_exceeded"
    assert settlement["measured_m3"] == "700.0" and settlement["reservation_held"] is True
    assert settlement["flags"] == ["MANUAL_USE_EXCEEDED_RESERVATION", "AQUIFER_SHARE_EXCEEDED"]
    assert result.actual_volume_m3 == 700.0
    row = await _row(ctx, execution_id)
    assert row["state"] == "confirmed"
    assert json.loads(row["as_applied"])["actual_volume_m3"] == 700.0
    assert (await _events(ctx, execution_id))[-1][1]["aquifer_settlement"] == settlement
    # Nothing was booked as less than it was; the reservation still holds the share.
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"active"}
    used, unsettled, remaining = await _balance(ctx)
    assert used == 0 and unsettled >= Decimal("600") and remaining <= Decimal("50")


async def test_cancel_before_start_releases_and_cancel_after_start_is_refused(
    manual_live, monkeypatch
):
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    cancelled = await _transition(route, ctx, execution_id, "cancelled")
    assert len(cancelled["water_reservation"]["released_reservation_ids"]) == 2
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"cancelled"}
    assert await _balance(ctx) == (Decimal("0"), Decimal("0"), Decimal("2500"))

    drawn = await _approved_and_started(route, ctx, "f2")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, drawn, "cancelled")
    assert refused.value.detail == "AQUIFER_MANUAL_SETTLEMENT_REQUIRED"
    assert (await _row(ctx, drawn))["state"] == "stopped"
    assert {r["state"] for r in await _reservations(ctx, drawn)} == {"active"}


async def test_a_replayed_confirmation_never_settles_twice(manual_live, monkeypatch):
    from api.irrigation_manual_execution import ManualAsAppliedResult, settle_manual_execution
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)
    first = await _confirm(route, ctx, execution_id, meter="500")
    assert first.aquifer_settlement["status"] == "settled"

    with pytest.raises(HTTPException) as replay:
        await _confirm(route, ctx, execution_id, meter="500")
    assert replay.value.status_code == 409
    # The settlement step itself is idempotent: a replay finds the settled row and writes nothing.
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        again = await settle_manual_execution(
            app,
            tenant_id=str(ctx["tenant"]),
            execution_id=execution_id,
            as_applied=ManualAsAppliedResult.model_validate(
                {
                    **first.model_dump(exclude={"aquifer_settlement", "plan_violations"}),
                }
            ),
        )
    assert again["status"] == "replayed" and Decimal(again["proven_m3"]) == Decimal("500")
    assert await _balance(ctx) == (Decimal("500"), Decimal("0"), Decimal("2000"))


async def test_an_estimate_is_provisional_and_never_booked_as_proven_use(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(
        route, ctx, mode="manual_estimated", nominal_flow="25"
    )

    result = await _confirm(route, ctx, execution_id, meter=None)
    assert result.quality == "estimated_nominal"
    settlement = result.aquifer_settlement
    assert settlement["status"] == "provisional_unconfirmed"
    assert settlement["reservation_held"] is True
    assert Decimal(settlement["estimated_m3"]) == Decimal(str(result.actual_volume_m3))
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"active"}
    used, unsettled, _ = await _balance(ctx)
    assert used == 0 and unsettled >= Decimal("600")


# ── recovery ──────────────────────────────────────────────────────────────────────────────────
async def test_a_lost_execution_keeps_its_reservation_until_reconciliation(
    manual_live, monkeypatch
):
    """Started, then the operator is never heard from again: elapsed time must not free the share."""
    from api.irrigation_reservation_lifecycle import expire_due, held_for_reconciliation

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    await _transition(route, ctx, execution_id, "started")

    later = ctx["now"] + 10 * HOUR
    app = ctx["app"]
    async with app.transaction(isolation="read_committed"):
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        assert await expire_due(app, tenant_id=ctx["tenant"], now=later) == 0
        held = await held_for_reconciliation(app, tenant_id=ctx["tenant"], now=later)
    rows = await _reservations(ctx, execution_id)
    assert {r["state"] for r in rows} == {"active"}
    # The aquifer-charged row is listed for reconciliation; it was never expired.
    assert len([r for r in rows if r["reservation_id"] in held]) == 1
    _, unsettled, _ = await _balance(ctx)
    assert unsettled >= Decimal("600")


# ── the next decision ─────────────────────────────────────────────────────────────────────────
async def test_the_next_decision_is_sized_by_the_settled_use(manual_live, monkeypatch):
    """After 2000 m³ is settled on f1, f2's 600 m³ plan no longer fits the 2500 m³ share."""
    from api.irrigation_source_binding import aquifer_depth_cap_mm
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    cap_before = aquifer_depth_cap_mm((await _balance(ctx))[2], area_ha=3.0)
    execution_id = await _approved_and_started(route, ctx, volume="2000")
    await _confirm(route, ctx, execution_id, meter="2000")

    used, unsettled, remaining = await _balance(ctx)
    assert (used, unsettled, remaining) == (Decimal("2000"), Decimal("0"), Decimal("500"))
    cap_after = aquifer_depth_cap_mm(remaining, area_ha=3.0)
    assert cap_before > cap_after == pytest.approx(16.66, abs=0.01)

    nxt = await _execution(ctx, "f2")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, nxt, "approved")
    assert refused.value.detail == "PERIOD_VOLUME_EXCEEDED"
    small = await _execution(ctx, "f2", volume="450")
    assert (await _transition(route, ctx, small, "approved"))["state"] == "approved"


# ── review of #2004: the emergency exception, live inputs of the four reservation modules ───────
async def test_an_emergency_start_cannot_be_cancelled_without_its_use(manual_live, monkeypatch):
    """Drawn water never disappears by cancellation, reserved or not (DECISION-01)."""
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1", state="approved")
    await _transition(
        route, ctx, execution_id, "started", emergency_reason="frost protection, pump on site"
    )
    await _transition(route, ctx, execution_id, "stopped")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "cancelled")
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "AQUIFER_MANUAL_SETTLEMENT_REQUIRED",
    )
    assert (await _row(ctx, execution_id))["state"] == "stopped"
    assert [state for state, _ in await _events(ctx, execution_id)] == ["started", "stopped"]
    # The only way out records the use as an exception awaiting reconciliation.
    confirmed = await _confirm(route, ctx, execution_id, meter="250")
    assert confirmed.aquifer_settlement["status"] == ("exception_unreserved_pending_reconciliation")


@pytest.mark.parametrize("member", ["aquifer", "valve"])
async def test_start_refuses_a_reservation_that_is_no_longer_held(manual_live, monkeypatch, member):
    """A path row cancelled after approval: the start activates nothing and writes nothing."""
    from api.irrigation_reservation_lifecycle import transition
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    reservation = (await _transition(route, ctx, execution_id, "approved"))["water_reservation"]
    await _scope(ctx["admin"], ctx["tenant"])
    charged = await ctx["admin"].fetchval(
        "SELECT reservation_id FROM irrigation_resource_reservations "
        "WHERE execution_ref_id=$1 AND resource_node_id=$2",
        execution_id,
        ctx["n1"],
    )
    victim = next(
        rid
        for rid in reservation["reservation_ids"]
        if (str(rid) == str(charged)) == (member == "aquifer")
    )
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        await transition(
            app, tenant_id=ctx["tenant"], reservation_id=UUID(str(victim)), target_state="cancelled"
        )
    before = sorted(
        (str(r["reservation_id"]), r["state"]) for r in await _reservations(ctx, execution_id)
    )
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "started")
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "AQUIFER_MANUAL_RESERVATION_NOT_LIVE",
    )
    after = sorted(
        (str(r["reservation_id"]), r["state"]) for r in await _reservations(ctx, execution_id)
    )
    assert after == before and "active" not in {state for _, state in after}
    assert (await _row(ctx, execution_id))["state"] == "approved"


async def test_a_refused_settlement_reaches_the_answer_and_the_event(manual_live, monkeypatch):
    """A settlement fault is reported, recorded and leaves the reservation counted — never None."""
    from api import irrigation_source_binding

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)

    async def missing_budget(*_a, **_k):
        raise ValueError("AQUIFER_SETTLEMENT_BUDGET_MISSING")

    monkeypatch.setattr(irrigation_source_binding, "settle_aquifer_reservation", missing_budget)
    result = await _confirm(route, ctx, execution_id, meter="400")
    expected = {
        "status": "settlement_refused",
        "reason": "AQUIFER_SETTLEMENT_BUDGET_MISSING",
        "volume_m3": "400.0",
        "volume_basis": "measured",
        "reservation_held": True,
    }
    assert result.aquifer_settlement == expected
    assert (await _events(ctx, execution_id))[-1][1]["aquifer_settlement"] == expected
    assert (await _row(ctx, execution_id))["state"] == "confirmed"
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"active"}
    used, unsettled, _ = await _balance(ctx)
    assert used == 0 and unsettled >= Decimal("600")


def _activation_gate(monkeypatch, status: int, body: dict) -> None:
    """The REAL activation adapter, enforcing, against a decision service answering ``status``."""
    import httpx
    from api import irrigation_activation_gate as gate

    monkeypatch.setenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", "1")
    monkeypatch.setenv("ACTIVATION_ENVIRONMENT_ID", "manual-cert-env")
    real = httpx.AsyncClient

    def answer(request):
        return httpx.Response(status, json=body)

    monkeypatch.setattr(
        gate.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(answer))
    )


_GATE_ENABLED = {
    "environment_id": "manual-cert-env",
    "enforced": True,
    "effective_enabled": True,
    "gate_state": "enabled",
}


@pytest.mark.parametrize(
    ("status", "body", "admitted"),
    [
        (403, {"detail": "disabled"}, False),
        (503, {}, False),
        (200, {**_GATE_ENABLED, "gate_state": "revoked"}, False),
        (200, _GATE_ENABLED, True),
    ],
)
async def test_the_activation_gate_decides_the_approval(
    manual_live, monkeypatch, status, body, admitted
):
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    _activation_gate(monkeypatch, status, body)
    if admitted:
        out = await _transition(route, ctx, execution_id, "approved")
        assert out["state"] == "approved" and len(out["water_reservation"]["reservation_ids"]) == 2
        return
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "approved")
    assert (refused.value.status_code, refused.value.detail) == (
        403,
        "IRR_F01_RESERVATION_NOT_ACTIVATED",
    )
    assert (await _row(ctx, execution_id))["state"] == "recommended"
    assert await _reservations(ctx, execution_id) == []


async def _rebind(ctx, mode: str) -> None:
    admin, tenant, field = ctx["admin"], ctx["tenant"], ctx["f1"]
    if mode == "binding_deleted":
        await admin.execute(
            "DELETE FROM irrigation_target_bindings WHERE tenant_id=$1 AND target_id=$2",
            tenant,
            field,
        )
    elif mode == "path_cut":
        await admin.execute(
            "DELETE FROM irrigation_hydraulic_segments WHERE tenant_id=$1 AND to_node_id=$2",
            tenant,
            ctx["nv"],
        )
    elif mode == "retargeted":
        await admin.execute(
            "UPDATE irrigation_target_bindings SET valid_to=$3 WHERE tenant_id=$1 AND target_id=$2",
            tenant,
            field,
            ctx["now"] - 2 * HOUR,
        )
        await admin.execute(
            "INSERT INTO irrigation_target_bindings (tenant_id, project_id, terminal_node_id, "
            "target_type, target_id, target_version_id, valid_from) "
            "VALUES ($1,$2,$3,'field',$4,'tv1',$5)",
            tenant,
            ctx["project"],
            ctx["nv2"],
            field,
            ctx["now"] - 2 * HOUR,
        )


@pytest.mark.parametrize(
    ("mode", "detail"),
    [
        ("binding_deleted", "AQUIFER_MANUAL_HYDRAULIC_TARGET_UNBOUND"),
        ("path_cut", "unreachable"),
    ],
)
async def test_the_resolved_target_and_path_decide_the_approval(
    manual_live, monkeypatch, mode, detail
):
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _rebind(ctx, mode)
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "approved")
    assert (refused.value.status_code, refused.value.detail) == (409, detail)
    assert (await _row(ctx, execution_id))["state"] == "recommended"
    assert await _reservations(ctx, execution_id) == []


async def _reserved_nodes(ctx, execution_id) -> set:
    await _scope(ctx["admin"], ctx["tenant"])
    rows = await ctx["admin"].fetch(
        "SELECT resource_node_id FROM irrigation_resource_reservations "
        "WHERE tenant_id=$1 AND execution_ref_id=$2",
        ctx["tenant"],
        execution_id,
    )
    return {r["resource_node_id"] for r in rows}


async def test_a_successor_binding_moves_the_reserved_valve(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    first = await _execution(ctx, "f1")
    await _transition(route, ctx, first, "approved")
    assert await _reserved_nodes(ctx, first) == {ctx["n1"], ctx["nv"]}
    await _transition(route, ctx, first, "cancelled")
    await _rebind(ctx, "retargeted")
    second = await _execution(ctx, "f1")
    await _transition(route, ctx, second, "approved")
    assert await _reserved_nodes(ctx, second) == {ctx["n1"], ctx["nv2"]}


async def test_a_held_valve_refuses_a_second_execution_until_released(manual_live, monkeypatch):
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "5000")
    holder = await _execution(ctx, "f1", volume="100")
    await _transition(route, ctx, holder, "approved")
    waiting = await _execution(ctx, "f1", volume="100")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, waiting, "approved")
    assert (refused.value.status_code, refused.value.detail) == (409, "RESOURCE_CONFLICT")
    assert await _reservations(ctx, waiting) == []
    await _transition(route, ctx, holder, "cancelled")
    assert (await _transition(route, ctx, waiting, "approved"))["state"] == "approved"


async def test_a_plan_exactly_equal_to_the_share_is_refused_fail_safe(manual_live, monkeypatch):
    """The reserved flow is rounded up, so an exact fit is refused rather than over-committed."""
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "600")
    exact = await _execution(ctx, "f1", volume="600")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, exact, "approved")
    assert (refused.value.status_code, refused.value.detail) == (409, "PERIOD_VOLUME_EXCEEDED")
    smaller = await _execution(ctx, "f2", volume="599.9")
    assert (await _transition(route, ctx, smaller, "approved"))["state"] == "approved"


async def _end_well_assignment(ctx, field_key="f1") -> None:
    await ctx["admin"].execute(
        "UPDATE field_irrigation_source_assignments SET valid_to = now() - interval '1 second' "
        "WHERE tenant_id=$1 AND field_id=$2",
        ctx["tenant"],
        ctx[field_key],
    )


async def test_a_field_that_left_its_well_cannot_start_on_its_reservation(manual_live, monkeypatch):
    """Approved on a well, the assignment ends: the start is refused, not run unreserved, and the
    reservation is released only by an explicit cancellation that records why."""
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    await _end_well_assignment(ctx)
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "started")
    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED",
    )
    assert (await _row(ctx, execution_id))["state"] == "approved"
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"reserved"}
    cancelled = await _transition(route, ctx, execution_id, "cancelled")
    assert cancelled["water_reservation"]["reason"] == "manual_execution_cancelled_from_approved"
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"cancelled"}


async def test_an_emergency_over_a_cancelled_reservation_is_labelled_unreserved(
    manual_live, monkeypatch
):
    from api.irrigation_reservation_lifecycle import transition

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        for row in await _reservations(ctx, execution_id):
            await transition(
                app,
                tenant_id=ctx["tenant"],
                reservation_id=row["reservation_id"],
                target_state="cancelled",
            )
    await _transition(
        route, ctx, execution_id, "started", emergency_reason="frost protection, pump on site"
    )
    await _transition(route, ctx, execution_id, "stopped")
    settlement = (await _confirm(route, ctx, execution_id, meter="300")).aquifer_settlement
    assert settlement["status"] == "exception_unreserved_pending_reconciliation"
    assert settlement["reservation_held"] is False
    assert settlement["reservation_state"] == "cancelled"
    assert "AQUIFER_EMERGENCY_UNRESERVED_USE" in settlement["flags"]
    assert (await _events(ctx, execution_id))[-1][1]["aquifer_settlement"] == settlement
    used, unsettled, _ = await _balance(ctx)
    assert (used, unsettled) == (Decimal("0"), Decimal("0"))


# ── DECISION-02 at the moment of action: a hazard recorded after approval stops the start ──────
BLOCKED = (409, "water_salinity_gate_blocked")


async def _sample(conn, ctx, ec: str, *, certified: bool, age: timedelta) -> None:
    """2003's own writer on ``conn``, inside the caller's transaction."""
    from api.canonical_well_capability import WaterQualitySampleRequest, record_water_quality

    now = datetime.now(UTC)
    body = {"sampled_at": now - age, "ec_ds_m": ec}
    if certified:
        body |= {"quality": "certified", "laboratory": "Synthetic Lab", "report_ref": "WQ-start"}
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
    await record_water_quality(
        conn,
        WaterQualitySampleRequest(**body),
        tenant_id=str(ctx["tenant"]),
        source_id=str(ctx["source"]),
        actor_id=str(uuid4()),
        now=now,
    )


async def _record(ctx, ec: str, *, certified: bool, age: timedelta = timedelta(0)) -> None:
    async with ctx["peer"].transaction():
        await _sample(ctx["peer"], ctx, ec, certified=certified, age=age)


async def _approved_on_clean_water(route, ctx) -> str:
    """A limit of 3 dS/m, a certified in-limit result, and an approved (reserved) execution."""
    await ctx["admin"].execute(
        "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m = 3 WHERE id = $1",
        ctx["source"],
    )
    await _record(ctx, "1.2", certified=True, age=timedelta(days=1))
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    return execution_id


async def _start_result(route, ctx, execution_id, **extra):
    from fastapi import HTTPException

    try:
        await _transition(route, ctx, execution_id, "started", **extra)
    except HTTPException as exc:
        return exc.status_code, exc.detail
    return 200, "started"


async def _snapshot(ctx, execution_id):
    return (
        dict(await _row(ctx, execution_id)),
        await _reservations(ctx, execution_id),
        await _events(ctx, execution_id),
    )


async def _until_waiting(task) -> None:
    """Return once a backend of this database waits for a lock while ``task`` is running.

    On its own connection: the start's plan readback uses the fixture's admin connection."""
    watch = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    try:
        for _ in range(200):
            assert not task.done(), task.result()
            if await watch.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock')"
            ):
                return
            await asyncio.sleep(0.02)
    finally:
        await watch.close()
    raise AssertionError("the start never waited")


@pytest.mark.parametrize("certified", [True, False], ids=["pending-certified", "unvalidated"])
async def test_a_hazard_recorded_after_approval_refuses_the_start(
    manual_live, monkeypatch, certified
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    execution_id = await _approved_on_clean_water(route, ctx)
    await _record(ctx, "4.5", certified=certified)
    before = await _snapshot(ctx, execution_id)
    assert {r["state"] for r in before[1]} == {"reserved"}
    assert await _start_result(route, ctx, execution_id) == BLOCKED
    # The emergency exception covers a missing reservation, never harmful water.
    emergency = {"emergency_reason": "frost protection, pump on site"}
    assert await _start_result(route, ctx, execution_id, **emergency) == BLOCKED
    assert await _snapshot(ctx, execution_id) == before


async def test_clean_water_starts_and_a_later_hazard_never_holds_the_stop_or_the_settlement(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    execution_id = await _approved_on_clean_water(route, ctx)
    assert await _start_result(route, ctx, execution_id) == (200, "started")
    await _record(ctx, "4.5", certified=True)
    await _transition(route, ctx, execution_id, "stopped")
    settlement = (await _confirm(route, ctx, execution_id, meter="300")).aquifer_settlement
    assert settlement["status"] == "settled", settlement


async def test_a_blocked_source_is_not_reserved_and_an_unreadable_one_does_not_start(
    manual_live, monkeypatch
):
    from api import irrigation_runtime_orchestrator as orchestrator
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    execution_id = await _approved_on_clean_water(route, ctx)

    async def unreadable(*_args, **_kwargs):
        raise asyncpg.InterfaceError("synthetic read failure")

    before = await _snapshot(ctx, execution_id)
    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "resolve_active_bindings", unreadable)
        assert await _start_result(route, ctx, execution_id) == (
            409,
            "water_source_binding_unresolved",
        )
    assert await _snapshot(ctx, execution_id) == before

    await _record(ctx, "4.5", certified=False)
    second = await _execution(ctx, "f2")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, second, "approved")
    assert (refused.value.status_code, refused.value.detail) == BLOCKED
    assert await _reservations(ctx, second) == []


async def test_a_start_waits_for_a_decision_about_its_source(manual_live, monkeypatch):
    """An in-limit result holds the source lock: the start waits, then sees the stop written since."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    execution_id = await _approved_on_clean_water(route, ctx)
    before = await _snapshot(ctx, execution_id)
    async with ctx["peer"].transaction():
        await _sample(ctx["peer"], ctx, "1.1", certified=True, age=timedelta(hours=1))
        start = asyncio.create_task(_start_result(route, ctx, execution_id))
        await _until_waiting(start)
        await _sample(ctx["peer"], ctx, "4.5", certified=True, age=timedelta(0))
    assert await asyncio.wait_for(start, 20) == BLOCKED
    assert await _snapshot(ctx, execution_id) == before


async def test_a_reading_committed_while_the_start_waits_for_its_reservation_is_seen(
    manual_live, monkeypatch
):
    """An unvalidated reading takes no lock, so the gate must read after the start's lock waits."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    execution_id = await _approved_on_clean_water(route, ctx)
    before = await _snapshot(ctx, execution_id)
    holder = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    try:
        async with holder.transaction():
            await holder.execute(
                "SELECT 1 FROM irrigation_resource_reservations WHERE tenant_id = $1"
                " AND execution_ref_id = $2 FOR UPDATE",
                ctx["tenant"],
                execution_id,
            )
            start = asyncio.create_task(_start_result(route, ctx, execution_id))
            await _until_waiting(start)
            await _record(ctx, "4.5", certified=False)
    finally:
        await holder.close()
    assert await asyncio.wait_for(start, 20) == BLOCKED
    assert await _snapshot(ctx, execution_id) == before


# ── the automatic path: the execute endpoint refuses to queue an opening on blocked water ───────
async def _execute(monkeypatch, ctx, *, command="open_valve", target_type="equipment", inner=None):
    """The real endpoint; only decision-service is replaced. Returns (outcome, requests sent)."""
    from api import decision_service_client
    from api.routers import decision_review
    from fastapi import HTTPException

    sent = []

    async def queue(authorization_id, body, *, tenant_id, requested_by):
        sent.append(body)
        return {
            **body,
            "tenant_id": tenant_id,
            "status": "ok",
            "authoritative": True,
            "persisted": True,
            "execution_state": "queued",
            "requested_by": requested_by,
            "requested_at": "2026-12-23T00:00:00Z",
            "execution_request_id": "xreq-1",
        }

    monkeypatch.setattr(decision_service_client, "create_execution_request", queue)
    payload = {"command": command, "field_id": ctx["f1"], "duration_sec": 60}
    req = decision_review.ExecutionRequest(
        dispatch_authorization_id="auth-1",
        execution_plan_id="plan-1",
        decision_id="dec-1",
        target_type=target_type,
        target_id="valve-1",
        operation_type="irrigation",
        command_payload=payload | ({"payload": inner} if inner else {}),
        idempotency_key="k-1",
    )
    try:
        answer = await decision_review.create_authorized_execution_request(
            "auth-1", req, user=_user(ctx)
        )
    except HTTPException as exc:
        return (exc.status_code, exc.detail), len(sent)
    return (200, answer["state"]), len(sent)


async def test_execute_refuses_an_opening_while_the_water_is_blocked(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _approved_on_clean_water(route, ctx)
    queued = ((200, "queued"), 1)
    assert await _execute(monkeypatch, ctx) == queued
    await _record(ctx, "4.5", certified=False)
    assert await _execute(monkeypatch, ctx) == (BLOCKED, 0)
    # A close in the outer layer does not hide an opening in the one the actuator also reads.
    decoy = await _execute(monkeypatch, ctx, command="close_valve", inner={"cmd": "open_valve"})
    assert decoy == (BLOCKED, 0)
    # Closing and hand-off to a person are never held; an unnamed command may open.
    assert await _execute(monkeypatch, ctx, command="close_valve") == queued
    assert await _execute(monkeypatch, ctx, target_type="task") == queued
    assert await _execute(monkeypatch, ctx, command="") == (BLOCKED, 0)


async def test_execute_waits_for_a_decision_about_its_source(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _approved_on_clean_water(route, ctx)
    async with ctx["peer"].transaction():
        await _sample(ctx["peer"], ctx, "1.1", certified=True, age=timedelta(hours=1))
        execute = asyncio.create_task(_execute(monkeypatch, ctx))
        await _until_waiting(execute)
        await _sample(ctx["peer"], ctx, "4.5", certified=True, age=timedelta(0))
    assert await asyncio.wait_for(execute, 20) == (BLOCKED, 0)


async def test_execute_refuses_unreadable_water_and_a_refusal_consumes_nothing(
    manual_live, monkeypatch
):
    from api import irrigation_runtime_orchestrator as orchestrator

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _approved_on_clean_water(route, ctx)

    async def unreadable(*_args, **_kwargs):
        raise asyncpg.InterfaceError("synthetic read failure")

    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "resolve_active_bindings", unreadable)
        refused = await _execute(monkeypatch, ctx)
    assert refused == ((409, "water_source_binding_unresolved"), 0)
    # Readable again: the same authorization goes through, because nothing was sent before.
    assert await _execute(monkeypatch, ctx) == ((200, "queued"), 1)


async def test_a_missing_sample_is_named_apart_from_a_hazard(manual_live, monkeypatch):
    """The user must know whether to take a sample or to stop using the source."""
    from fastapi import HTTPException

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await ctx["admin"].execute(
        "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m = 3 WHERE id = $1",
        ctx["source"],
    )
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    missing = (409, "water_quality_sample_required")
    with pytest.raises(HTTPException) as refused:
        await _transition(route, ctx, execution_id, "approved")
    assert (refused.value.status_code, refused.value.detail) == missing
    assert await _execute(monkeypatch, ctx) == (missing, 0)
    await _record(ctx, "1.2", certified=False)  # in limit, but no specialist validated it
    assert await _execute(monkeypatch, ctx) == (missing, 0)
    await _record(ctx, "4.5", certified=False)
    assert await _execute(monkeypatch, ctx) == (BLOCKED, 0)


# ── independent review of #2033: real use is never erased, stranded or promised twice ───────────
EMERGENCY = {"emergency_reason": "frost protection, pump on site"}
AQUIFER_B = "cert-fixture:aquifer-manual-b"


async def _view(ctx, field_key="f2"):
    from api.irrigation_source_binding import remaining_aquifer_allocation

    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        return await remaining_aquifer_allocation(
            app,
            tenant_id=str(ctx["tenant"]),
            field_id=ctx[field_key],
            start=ctx["now"] + 6 * HOUR,
            end=ctx["now"] + 7 * HOUR,
        )


async def _refusal(call):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await call
    return refused.value.status_code, refused.value.detail


async def _observe(ctx, execution_id, field_key="f1") -> None:
    """A worker's meter reading for the running execution, through the task observation writer."""
    from api.irrigation_observations import IrrigationObservationInput
    from api.task_irrigation_observations import record_observation

    await ctx["admin"].execute(
        "INSERT INTO fields (field_id, tenant_id, name) VALUES ($1,$2,'cert')",
        ctx[field_key],
        ctx["tenant"],
    )
    task = await ctx["admin"].fetchval(
        "INSERT INTO field_tasks (tenant_id, field_id, task_type, status) "
        "VALUES ($1,$2,'irrigation','in_progress') RETURNING task_id",
        ctx["tenant"],
        ctx[field_key],
    )
    reading = IrrigationObservationInput(
        observation_id=uuid4(),
        execution_id=UUID(execution_id),
        source="farmer_task",
        outcome="irrigated",
        occurred_at=datetime.now(UTC),
        quantity_method="meter",
        meter_start_m3=100.0,
        meter_end_m3=150.0,
    )
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        await record_observation(app, _user(ctx, "u-worker"), str(task), reading)


async def test_a_meter_reading_does_not_erase_the_emergency_start(manual_live, monkeypatch):
    """An observation event repeats the execution's state; only approved→started is the start."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1", state="approved")
    await _transition(route, ctx, execution_id, "started", **EMERGENCY)
    await _observe(ctx, execution_id)
    await _transition(route, ctx, execution_id, "stopped")
    assert await _refusal(_transition(route, ctx, execution_id, "cancelled")) == (
        409,
        "AQUIFER_MANUAL_SETTLEMENT_REQUIRED",
    )
    settlement = (await _confirm(route, ctx, execution_id, meter="50")).aquifer_settlement
    assert settlement["status"] == "exception_unreserved_pending_reconciliation"
    assert settlement["emergency_reason"] == EMERGENCY["emergency_reason"]
    assert settlement["flags"] == ["AQUIFER_EMERGENCY_UNRESERVED_USE"]


async def _move_to_other_well(conn, ctx, field_key="f1") -> None:
    """The owner ends the field's assignment and puts it on the other well source."""
    await conn.execute(
        "UPDATE field_irrigation_source_assignments SET valid_to = now() "
        "WHERE tenant_id=$1 AND field_id=$2 AND valid_to IS NULL",
        ctx["tenant"],
        ctx[field_key],
    )
    await conn.execute(
        "INSERT INTO field_irrigation_source_assignments "
        "(tenant_id, field_id, water_source_id, valid_from) VALUES ($1,$2,$3,now())",
        ctx["tenant"],
        ctx[field_key],
        ctx["other_source"],
    )


async def _budget_b(ctx, share: str) -> None:
    await _insert_budget(
        ctx["app"],
        ctx,
        share=share,
        source=ctx["other_source"],
        kind="approved",
        aquifer=AQUIFER_B,
        authority=AUTHORITY,
        valid_from=ctx["period"][0],
        valid_to=ctx["period"][1] + timedelta(days=1),
        period=ctx["period"],
    )


@pytest.mark.parametrize("budgeted", [True, False], ids=["other-aquifer", "aquifer-unknown"])
async def test_a_field_moved_to_another_well_cannot_start_on_the_old_reservation(
    manual_live, monkeypatch, budgeted
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    if budgeted:
        await _budget_b(ctx, "1000")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    await _move_to_other_well(ctx["admin"], ctx)
    before = await _snapshot(ctx, execution_id)
    assert await _start_result(route, ctx, execution_id) == (
        409,
        "AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED",
    )
    assert await _snapshot(ctx, execution_id) == before
    await _transition(route, ctx, execution_id, "cancelled")
    assert await _balance(ctx) == (Decimal("0"), Decimal("0"), Decimal("2500"))


async def test_a_reassignment_cannot_slip_between_the_check_and_the_activation(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    await _budget_b(ctx, "1000")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    owner = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    try:
        async with owner.transaction():
            await _move_to_other_well(owner, ctx)
            # Refused at once, not queued: a start that waits holds the row a cancel needs.
            status, detail = await asyncio.wait_for(_start_result(route, ctx, execution_id), 10)
            assert (status, detail["reason_code"]) == (503, "write_in_progress")
    finally:
        await owner.close()
    start = await _start_result(route, ctx, execution_id)
    assert start == (409, "AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED")
    assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"reserved"}


async def test_an_unmoved_field_still_starts_after_its_budget_is_revoked(manual_live, monkeypatch):
    """The aquifer identity outlives a revocation, which never cancelled reservations (O4)."""
    from api.irrigation_source_binding import revoke_aquifer_budget

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    async with ctx["approver"].transaction():
        await revoke_aquifer_budget(
            ctx["approver"],
            tenant_id=str(ctx["tenant"]),
            shared_resource_id=AQUIFER,
            budget_version="v1",
            reason="synthetic certification",
        )
    assert await _start_result(route, ctx, execution_id) == (200, "started")


async def test_an_emergency_on_another_aquifer_is_recorded_against_the_one_drawn_from(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    await _budget_b(ctx, "1000")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    await _move_to_other_well(ctx["admin"], ctx)
    started = (await _transition(route, ctx, execution_id, "started", **EMERGENCY))[
        "water_reservation"
    ]
    assert started["refused_reason"] == "AQUIFER_MANUAL_RESERVATION_SOURCE_CHANGED"
    assert started["shared_resource_id"] == AQUIFER_B
    # Nothing will be drawn on the old aquifer: its share comes back, with the reason recorded.
    assert len(started["released"]["released_reservation_ids"]) == 2
    assert await _balance(ctx) == (Decimal("0"), Decimal("0"), Decimal("2500"))
    # Until it is confirmed the run holds its planned volume on the aquifer it draws on.
    assert (await _view(ctx, "f1")).unbooked_use_m3 == Decimal("600")

    await _transition(route, ctx, execution_id, "stopped")
    settlement = (await _confirm(route, ctx, execution_id, meter="250")).aquifer_settlement
    assert settlement["status"] == "exception_unreserved_pending_reconciliation"
    assert settlement["shared_resource_id"] == AQUIFER_B
    assert (await _events(ctx, execution_id))[-1][1]["aquifer_settlement"] == settlement
    moved = await _view(ctx, "f1")
    assert (moved.shared_resource_id, moved.unbooked_use_m3) == (AQUIFER_B, Decimal("250"))
    assert moved.remaining_m3 == Decimal("750")
    assert await _balance(ctx) == (Decimal("0"), Decimal("0"), Decimal("2500"))


async def _run_past_its_window(route, ctx):
    """Started inside a window of seconds, stopped after it closed: the real transitions."""
    valid_until = datetime.now(UTC) + timedelta(seconds=4)
    execution_id = await _execution(ctx, "f1", volume="1", valid_until=valid_until)
    await _transition(route, ctx, execution_id, "approved")
    await _transition(route, ctx, execution_id, "started")
    await asyncio.sleep((valid_until - datetime.now(UTC)).total_seconds() + 0.2)
    await _transition(route, ctx, execution_id, "stopped")
    row = await _row(ctx, execution_id)
    assert row["started_at"] < valid_until < row["stopped_at"]
    return execution_id, {"started_at": row["started_at"], "stopped_at": row["stopped_at"]}


async def test_use_after_the_window_closed_is_recorded_booked_once_and_flagged(
    manual_live, monkeypatch
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id, run = await _run_past_its_window(route, ctx)
    result = await _confirm(route, ctx, execution_id, meter="3", **run)
    assert result.plan_violations == ["EXECUTED_OUTSIDE_APPROVED_WINDOW"]
    assert result.actual_volume_m3 == 3.0
    assert result.aquifer_settlement["status"] == "settled"
    event = (await _events(ctx, execution_id))[-1][1]
    assert event["plan_recheck"]["violations"] == ["EXECUTED_OUTSIDE_APPROVED_WINDOW"]
    assert await _balance(ctx) == (Decimal("3"), Decimal("0"), Decimal("2497"))
    assert (await _refusal(_confirm(route, ctx, execution_id, meter="3", **run)))[0] == 409
    assert await _balance(ctx) == (Decimal("3"), Decimal("0"), Decimal("2497"))


async def test_a_run_outside_its_approval_is_not_reported_as_executed_as_approved(
    manual_live, monkeypatch
):
    from api.irrigation_closed_loop_runtime import record_manual_execution_outcome

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)
    ctx["plan_changes"] = {"review_state": "rejected"}
    digest = (await _confirm(route, ctx, execution_id, meter="600")).as_applied_digest
    await ctx["admin"].execute(
        "INSERT INTO irrigation_manual_ledger_reconciliations (tenant_id, execution_id, field_id,"
        " season_id, ledger_date, applied_depth_mm, applied_volume_m3, depletion_before_mm,"
        " depletion_after_mm, as_applied_digest, verification_digest, ledger_event_digest,"
        " payload, reconciled_by)"
        " VALUES ($1,$2::uuid,$3,'season-1',current_date,20,600,30,10,$4,$5,$6,'{}','u-v')",
        ctx["tenant"],
        execution_id,
        ctx["f1"],
        digest,
        "b" * 64,
        (ledger_digest := uuid4().hex + uuid4().hex),
    )
    completion = {
        "source": "manual",
        "execution_id": execution_id,
        "execution_plan_id": "xplan",
        "decision_id": "dec",
        "field_id": ctx["f1"],
        "season_id": "season-1",
        "planned_depth_mm": 20.0,
        "applied_depth_mm": 20.0,
        "observed_at": ctx["now"].isoformat(),
        "ledger_event_digest": ledger_digest,
        "source_digests": {"plan_digest": "c" * 64},
    }
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        out = await record_manual_execution_outcome(
            app, tenant_id=str(ctx["tenant"]), event_id=str(uuid4()), payload=completion
        )
    assert out["executed_as_approved"] == "outside_the_approval"


async def test_a_start_outside_the_window_is_still_refused(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    closing = datetime.now(UTC) + timedelta(seconds=2)
    execution_id = await _execution(ctx, "f1", volume="1", valid_until=closing)
    await _transition(route, ctx, execution_id, "approved")
    await asyncio.sleep(2.2)
    refused = (409, "EXECUTION_WINDOW_EXPIRED")
    assert await _start_result(route, ctx, execution_id) == refused
    assert await _start_result(route, ctx, execution_id, **EMERGENCY) == refused


@pytest.mark.parametrize(
    ("changes", "violation"),
    [
        ({"review_state": "rejected"}, "APPROVAL_WITHDRAWN"),
        ({"current_decision_value_digest": "e" * 64}, "APPROVED_DECISION_VERSION_CHANGED"),
        ({"plan_digest": "f" * 64}, "APPROVED_PLAN_DIGEST_CHANGED"),
        ({"bound": False}, "APPROVED_PLAN_NOT_BOUND"),
        ({"operation_type": "fertigation"}, "APPROVED_PLAN_OPERATION_MISMATCH"),
        ({"plan_state": "cancelled"}, "APPROVED_PLAN_STATE_MISMATCH"),
        ({"planned_end": None}, "APPROVED_PLAN_WINDOW_UNVERIFIED"),
        ({"planned_end": "2030-01-01T00:00:00+00:00"}, "APPROVED_PLAN_WINDOW_MISMATCH"),
    ],
)
async def test_a_plan_changed_after_the_start_never_strands_the_water(
    manual_live, monkeypatch, changes, violation
):
    """The same change refuses a start and is recorded, with the water, on a started run."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)
    waiting = await _execution(ctx, "f2", volume="100")
    await _transition(route, ctx, waiting, "approved")
    ctx["plan_changes"] = changes
    assert await _start_result(route, ctx, waiting) == (409, violation)
    result = await _confirm(route, ctx, execution_id, meter="500")
    assert result.plan_violations == [violation]
    assert result.aquifer_settlement["status"] == "settled"
    assert (await _events(ctx, execution_id))[-1][1]["plan_recheck"]["violations"] == [violation]
    assert (await _balance(ctx))[0] == Decimal("500")


@pytest.mark.parametrize(
    ("changes", "down", "reason"),
    [
        ({"execution_plan_id": "another"}, False, "APPROVED_PLAN_IDENTITY_MISMATCH"),
        ({"decision_id": "another"}, False, "APPROVED_DECISION_IDENTITY_MISMATCH"),
        ({"authoritative": False}, False, "APPROVED_PLAN_STATE_NOT_AUTHORITATIVE"),
        ({}, True, "APPROVED_PLAN_RECHECK_UNAVAILABLE"),
    ],
)
async def test_an_unproven_plan_identity_still_refuses_and_can_be_retried(
    manual_live, monkeypatch, changes, down, reason
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)
    before = await _snapshot(ctx, execution_id)
    ctx["plan_changes"], ctx["plan_service_down"] = changes, down
    assert await _refusal(_confirm(route, ctx, execution_id, meter="500")) == (409, reason)
    assert await _snapshot(ctx, execution_id) == before
    ctx["plan_changes"], ctx["plan_service_down"] = {}, False
    result = await _confirm(route, ctx, execution_id, meter="500")
    assert (result.plan_violations, result.aquifer_settlement["status"]) == ([], "settled")


@pytest.mark.parametrize(
    "typo",
    [{"stopped_at": 2 * HOUR}, {"started_at": -2 * HOUR}, {"stopped_at": timedelta(days=1)}],
    ids=["stopped-later", "started-earlier", "another-day"],
)
async def test_times_that_contradict_the_recorded_run_are_corrected_not_booked(
    manual_live, monkeypatch, typo
):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)
    before = await _snapshot(ctx, execution_id)
    wrong = {key: ctx["now"] + shift for key, shift in typo.items()}
    assert await _refusal(
        _confirm(route, ctx, execution_id, meter=None, measured_flow_m3_h=100, **wrong)
    ) == (409, "EXECUTED_TIMES_CONTRADICT_RECORDED_RUN")
    assert await _snapshot(ctx, execution_id) == before
    result = await _confirm(route, ctx, execution_id, meter="500")
    assert result.aquifer_settlement["status"] == "settled"


def _once(view, drawn: str) -> bool:
    """Reserved plus unbooked is the drawn volume, each term rounded up to 1e-6 m³."""
    excess = view.unsettled_reserved_m3 + view.unbooked_use_m3 - Decimal(drawn)
    return Decimal(0) <= excess <= Decimal("0.000002") and view.unbooked_use_m3 > 0


async def test_water_above_the_share_is_not_promised_again(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "1000")
    execution_id = await _approved_and_started(route, ctx)
    before = await _view(ctx)
    settlement = (await _confirm(route, ctx, execution_id, meter="1100")).aquifer_settlement
    assert settlement["status"] == "pending_share_exceeded"
    view = await _view(ctx)
    # Only the part above the held reservation is added: 1100 m³ in all, counted once.
    assert _once(view, "1100")
    assert (view.used_m3, view.remaining_m3) == (Decimal("0"), Decimal("0"))
    assert Decimal("100") <= view.deficit_m3 <= Decimal("100.000002")
    assert view.to_dict()["unbooked_use_m3"] == str(view.unbooked_use_m3)
    # The budget is the same version; the balance read from it is not.
    assert view.budget_digest == before.budget_digest and view.digest != before.digest
    other = await _execution(ctx, "f2", volume="300")
    assert await _refusal(_transition(route, ctx, other, "approved")) == (
        409,
        "PERIOD_VOLUME_EXCEEDED",
    )


async def test_emergency_use_reduces_the_share(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "100")
    execution_id = await _execution(ctx, "f1", state="approved", volume="95")
    await _transition(route, ctx, execution_id, "started", **EMERGENCY)
    await _transition(route, ctx, execution_id, "stopped")
    # Declared, so it can never be booked as proven; it is still water drawn from the share.
    settlement = (
        await _confirm(route, ctx, execution_id, meter=None, manual_volume_m3=95)
    ).aquifer_settlement
    assert settlement["shared_resource_id"] == AQUIFER
    view = await _view(ctx)
    assert (view.unbooked_use_m3, view.remaining_m3) == (Decimal("95"), Decimal("5"))
    other = await _execution(ctx, "f2", volume="90")
    assert await _refusal(_transition(route, ctx, other, "approved")) == (
        409,
        "PERIOD_VOLUME_EXCEEDED",
    )
    small = await _execution(ctx, "f2", volume="4")
    assert (await _transition(route, ctx, small, "approved"))["state"] == "approved"


async def test_an_emergency_without_any_volume_evidence_holds_its_plan(manual_live, monkeypatch):
    """Unknown is not zero: with nothing measured or declared the planned volume stays held."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "1000")
    execution_id = await _execution(ctx, "f1", state="approved")
    await _transition(route, ctx, execution_id, "started", **EMERGENCY)
    await _transition(route, ctx, execution_id, "stopped")
    settlement = (await _confirm(route, ctx, execution_id, meter=None)).aquifer_settlement
    assert settlement["volume_basis"] == "none"
    assert (await _view(ctx)).unbooked_use_m3 == Decimal("600")


async def test_unbooked_use_leaves_the_balance_once_a_settlement_books_it(manual_live, monkeypatch):
    """An emergency past a half-dead path: the aquifer row stays held, then the owner settles."""
    from api.irrigation_reservation_lifecycle import transition
    from api.irrigation_source_binding import settle_aquifer_reservation

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    await _scope(ctx["admin"], ctx["tenant"])
    nodes = {
        r["resource_node_id"]: r["reservation_id"]
        for r in await ctx["admin"].fetch(
            "SELECT reservation_id, resource_node_id FROM irrigation_resource_reservations "
            "WHERE execution_ref_id=$1",
            execution_id,
        )
    }
    app, tenant = ctx["app"], ctx["tenant"]

    async def move(node, state):
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
        await transition(app, tenant_id=tenant, reservation_id=nodes[ctx[node]], target_state=state)

    async with app.transaction():
        await move("nv", "cancelled")
    await _transition(route, ctx, execution_id, "started", **EMERGENCY)
    await _transition(route, ctx, execution_id, "stopped")
    settlement = (await _confirm(route, ctx, execution_id, meter="700")).aquifer_settlement
    assert settlement["status"] == "exception_unactivated_pending_reconciliation"
    view = await _view(ctx)
    assert _once(view, "700")
    async with app.transaction():
        await move("n1", "active")
        await settle_aquifer_reservation(
            app,
            tenant_id=str(tenant),
            reservation_id=nodes[ctx["n1"]],
            proven_m3=Decimal("700"),
        )
    view = await _view(ctx)
    assert (view.used_m3, view.unsettled_reserved_m3, view.unbooked_use_m3) == (700, 0, 0)
    assert view.remaining_m3 == Decimal("1800")


async def test_an_approval_reads_the_unbooked_use_under_the_aquifer_lock(manual_live, monkeypatch):
    """Use recorded while the approval waits for the aquifer is seen by that approval."""
    from api.irrigation_source_binding import aquifer_lock_key

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "1000")
    emergency = await _execution(ctx, "f1", state="approved", volume="800")
    waiting = await _execution(ctx, "f2", volume="300")
    async with ctx["peer"].transaction():
        await ctx["peer"].execute(
            "SELECT pg_advisory_xact_lock($1)", aquifer_lock_key(str(ctx["tenant"]), AQUIFER)
        )
        approval = asyncio.create_task(_refusal(_transition(route, ctx, waiting, "approved")))
        await _until_waiting(approval)
        await _transition(route, ctx, emergency, "started", **EMERGENCY)
    assert await asyncio.wait_for(approval, 20) == (409, "PERIOD_VOLUME_EXCEEDED")


@pytest.mark.parametrize("volume", [None, "abc", "NaN", "-5"])
async def test_an_unverifiable_unbooked_use_fails_closed(manual_live, monkeypatch, volume):
    from api.irrigation_source_binding import approved_aquifer_plan_budget

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    broken = await _execution(ctx, "f1", state="approved")
    await ctx["admin"].execute(
        "INSERT INTO irrigation_manual_execution_events (tenant_id, execution_id, from_state,"
        " to_state, actor_id, payload, event_digest)"
        " VALUES ($1,$2::uuid,'approved','started','u-operator',$3::jsonb,$4)",
        ctx["tenant"],
        broken,
        json.dumps(
            {
                "water_reservation": {
                    "exception": "AQUIFER_EMERGENCY_UNRESERVED_START",
                    "shared_resource_id": AQUIFER,
                    "planned_m3": volume,
                }
            }
        ),
        uuid4().hex + uuid4().hex,
    )
    other = await _execution(ctx, "f2", volume="100")
    assert await _refusal(_transition(route, ctx, other, "approved")) == (
        409,
        "AQUIFER_UNBOOKED_USE_UNVERIFIED",
    )
    app = ctx["app"]
    async with app.transaction():
        await app.execute("SELECT set_config('app.current_tenant', $1, true)", str(ctx["tenant"]))
        assert (
            await approved_aquifer_plan_budget(
                app,
                tenant_id=str(ctx["tenant"]),
                field_id=ctx["f2"],
                start=ctx["now"] + 6 * HOUR,
                end=ctx["now"] + 7 * HOUR,
            )
            is None
        )


async def test_a_blank_emergency_reason_starts_nothing(manual_live, monkeypatch):
    from pydantic import ValidationError

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1", state="approved")
    for blank in (" " * 20, "  fire \t\n   "):
        with pytest.raises(ValidationError):
            await _transition(route, ctx, execution_id, "started", emergency_reason=blank)
    assert (await _row(ctx, execution_id))["state"] == "approved"
    await _transition(
        route, ctx, execution_id, "started", emergency_reason="  frost protection, pump  "
    )
    assert (await _events(ctx, execution_id))[0][1]["emergency_reason"] == "frost protection, pump"


async def test_interruptions_longer_than_the_run_are_not_a_proven_zero(manual_live, monkeypatch):
    from pydantic import ValidationError

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _approved_and_started(route, ctx)
    flow = {"meter": None, "measured_flow_m3_h": 100}  # over the helper's five-minute run
    for minutes in (5, 60):
        with pytest.raises(ValidationError, match="INTERRUPTIONS_EXCEED_RUNTIME"):
            await _confirm(route, ctx, execution_id, interruptions_minutes=minutes, **flow)
    assert (await _balance(ctx))[1] >= Decimal("600")
    settled = await _confirm(route, ctx, execution_id, interruptions_minutes=2, **flow)
    assert Decimal(settled.aquifer_settlement["proven_m3"]) == Decimal("5")


async def test_an_emergency_on_a_well_not_yet_budgeted_counts_once_it_is(manual_live, monkeypatch):
    """The aquifer is unknown at the start, so the event names the well source it draws on."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    execution_id = await _execution(ctx, "f1", state="approved")
    started = await _transition(route, ctx, execution_id, "started", **EMERGENCY)
    assert started["water_reservation"]["shared_resource_id"] is None
    assert started["water_reservation"]["water_source_ids"] == [str(ctx["source"])]
    await _transition(route, ctx, execution_id, "stopped")
    await _confirm(route, ctx, execution_id, meter="250")
    await _budget(ctx, "1000")
    await _budget_b(ctx, "1000")
    view = await _view(ctx)
    assert (view.unbooked_use_m3, view.remaining_m3) == (Decimal("250"), Decimal("750"))
    assert (await _view(ctx, "other")).unbooked_use_m3 == Decimal("0")


async def test_a_lost_assignment_is_placed_by_the_seasons_well_graph(manual_live, monkeypatch):
    """The well gate still sees the season's graph, so the aquifer is read from the same well."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    await _end_well_assignment(ctx)
    async with ctx["admin"].transaction():
        # Only the well matters here; the other parents of a graph row are not seeded.
        await ctx["admin"].execute("SET LOCAL session_replication_role = replica")
        await ctx["admin"].execute(
            "INSERT INTO canonical_irrigation_capability_graphs (capability_id, tenant_id,"
            " project_id, field_id, season_id, well_id, pump_id, machine_id, controller_id,"
            " energy_system_id, status, maximum_flow_lps, maximum_daily_depth_mm,"
            " maximum_safe_depth_mm_event, terminal_pressure_bar, capability_digest, payload)"
            " SELECT 'cert-graph-' || gen_random_uuid(), $1, $2, $3, 'season-1', w.id,"
            " gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), gen_random_uuid(),"
            " 'verified', 1, 1, 1, 1, repeat('a', 64), '{}'::jsonb"
            " FROM irrigation_wells w WHERE w.tenant_id=$1 AND w.water_source_id=$4 LIMIT 1",
            ctx["tenant"],
            ctx["project"],
            ctx["f1"],
            ctx["source"],
        )
    assert await _start_result(route, ctx, execution_id) == (200, "started")


# ── one lock per field for its water sources (v353, ADR-0067) ───────────────────────────────────
_WELL_AGAIN = (
    "UPDATE field_irrigation_source_assignments SET status='active' "
    "WHERE tenant_id=$1 AND field_id=$2"
)


async def _refused_for_now(call) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(call, 10)
    assert refused.value.status_code == 503
    assert refused.value.detail["reason_code"] == "write_in_progress"


@pytest.mark.parametrize("target", ["approved", "started"])
async def test_a_decision_without_water_is_not_taken_beside_a_well_not_yet_committed(
    manual_live, monkeypatch, target
):
    """A field that is off its well asks for no reservation; a well coming back must be seen."""
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    await ctx["admin"].execute(
        _WELL_AGAIN.replace("'active'", "'suspended'"), ctx["tenant"], ctx["f1"]
    )
    before = {"state": "approved" if target == "started" else "recommended"}
    execution_id = await _execution(ctx, "f1", **before)
    await _scope(ctx["peer"], ctx["tenant"])
    async with ctx["peer"].transaction():
        await ctx["peer"].execute(_WELL_AGAIN, ctx["tenant"], ctx["f1"])
        await _refused_for_now(_transition(route, ctx, execution_id, target))
    assert (await _row(ctx, execution_id))["state"] == before["state"]
    if target == "started":
        answer = await _start_result(route, ctx, execution_id)
        assert answer == (409, "AQUIFER_MANUAL_RESERVATION_REQUIRED")
    else:
        answer = await _transition(route, ctx, execution_id, "approved")
        assert answer["water_reservation"]["reservation_ids"]
        assert {r["state"] for r in await _reservations(ctx, execution_id)} == {"reserved"}


async def _done_or_waiting(tasks) -> None:
    """Each task has ended, or one of them waits for a lock: what it holds, it holds now."""
    watch = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    try:
        async with asyncio.timeout(10):
            while not all(task.done() for task in tasks) and not await watch.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock')"
            ):
                await asyncio.sleep(0.01)
    finally:
        await watch.close()


async def _own_farm(ctx, monkeypatch) -> None:
    """Farm scope on; the operator, a manager and not the owner, was given the fields' farm."""
    farm, admin = f"farm-{uuid4().hex[:8]}", ctx["admin"]
    await admin.execute(
        "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2)", farm, ctx["tenant"]
    )
    await admin.execute(
        "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
        " VALUES ($1, 'u-operator', $2, 'cert')",
        ctx["tenant"],
        farm,
    )
    for key in ("f1", "f2"):
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id, farm_id, lat, lon, crop, area_ha)"
            " VALUES ($1, $1, $2, $3, 15.3, 44.2, 'wheat', 2)",
            ctx[key],
            ctx["tenant"],
            farm,
        )
        await admin.execute(
            "INSERT INTO irrigation_valves (valve_id, tenant_id, name, field_id)"
            " VALUES ($1, $2, 'valve', $3)",
            f"valve-{ctx[key]}",
            ctx["tenant"],
            ctx[key],
        )
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")


async def _edit_of_sources(ctx, field_key) -> None:
    from api.irrigation_source_binding import ReplaceSourceMix, change_field_sources
    from api.platform_runtime import tenant_connection

    user = _user(ctx)
    async with tenant_connection(user) as conn:
        await change_field_sources(
            conn,
            user,
            ctx[field_key],
            ReplaceSourceMix(
                source_action="replace_mix",
                expected_revision="0" * 64,
                sources=[{"source_id": str(ctx["source"]), "mixing_ratio": 1}],
            ),
            str(uuid4()),
        )


@pytest.mark.parametrize("beside", ["an_edit", "two_edits", "its_own_approval", "its_own_start"])
async def test_a_stop_never_waits_behind_somebody_who_wants_the_fields_lock(
    manual_live, monkeypatch, beside
):
    """Farm scope on, and somebody holds the lock. A stop by a manager needs the ``fields`` row
    and a cancel needs its execution's: neither may be held by a request that is waiting."""
    from api import idempotency
    from api.irrigation_source_binding import lock_field_water_sources
    from api.routers import irrigation

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _own_farm(ctx, monkeypatch)
    await _budget(ctx, "2500")
    running, waiting = await _execution(ctx, "f1"), await _execution(ctx, "f2")
    await _transition(route, ctx, running, "approved")
    await _transition(route, ctx, running, "started")
    wanted = "approved" if beside == "its_own_approval" else "started"
    if wanted == "started":
        await _transition(route, ctx, waiting, "approved")
    monkeypatch.setattr(idempotency, "LOCK_WAIT_S", 20)  # a wait is then no matter of timing
    valve = f"valve-{ctx['f1']}"
    closed = irrigation.ValveStateRequest(status="closed")
    others = {"an_edit": 1, "two_edits": 2}.get(beside)
    async with ctx["peer"].transaction():
        for field in sorted((ctx["f1"], ctx["f2"])):
            await lock_field_water_sources(ctx["peer"], ctx["tenant"], field)
        for field_key, act in (
            ("f1", lambda: irrigation.set_valve_state(valve, closed, idem=None, user=_user(ctx))),
            ("f1", lambda: _transition(route, ctx, running, "stopped")),
            ("f1", lambda: _confirm(route, ctx, running, meter="450")),
            ("f2", lambda: _transition(route, ctx, waiting, "cancelled")),
        ):
            if others:
                calls = [_edit_of_sources(ctx, field_key) for _ in range(others)]
            else:
                calls = [_transition(route, ctx, waiting, wanted)]
            blocked = [asyncio.create_task(_refused_for_now(call)) for call in calls]
            try:
                await _done_or_waiting(blocked)
                await asyncio.wait_for(act(), 5)
                await asyncio.gather(*blocked)
            finally:
                for task in blocked:
                    task.cancel()
    assert (await _row(ctx, running))["state"] == "confirmed"
    assert (await _row(ctx, waiting))["state"] == "cancelled"
    left = {r["state"] for r in await _reservations(ctx, waiting)}
    assert left == ({"cancelled"} if wanted == "started" else set())


def _gate_that_looks(monkeypatch, ctx, field) -> list[bool]:
    """The gate's answer is yes; the list says whether the field's lock was free at each call."""
    from api import irrigation_activation_gate as gate

    free = []

    async def enforce(**_):
        free.append(
            await ctx["peer"].fetchval(
                "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                f"field-water-source:{ctx['tenant']}:{field}",
            )
        )

    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    return free


async def test_an_approval_asks_the_gate_once_and_before_the_fields_lock(manual_live, monkeypatch):
    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    free = _gate_that_looks(monkeypatch, ctx, ctx["f1"])
    await _transition(route, ctx, execution_id, "approved")
    assert free == [True]


async def test_a_well_that_appears_after_the_gate_was_not_asked_reserves_nothing(
    manual_live, monkeypatch
):
    from api import irrigation_source_binding as binding

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    await ctx["admin"].execute(
        _WELL_AGAIN.replace("'active'", "'suspended'"), ctx["tenant"], ctx["f1"]
    )
    execution_id = await _execution(ctx, "f1")
    free = _gate_that_looks(monkeypatch, ctx, ctx["f1"])
    original, reads = binding.aquifer_allocation_blocker, []

    async def then_a_well(*args, **kw):
        answer = await original(*args, **kw)
        if not reads:
            await ctx["admin"].execute(_WELL_AGAIN, ctx["tenant"], ctx["f1"])
        reads.append(answer)
        return answer

    monkeypatch.setattr(binding, "aquifer_allocation_blocker", then_a_well)
    await _refused_for_now(_transition(route, ctx, execution_id, "approved"))
    assert len(reads) == 2 and free == []
    assert (await _row(ctx, execution_id))["state"] == "recommended"
    assert await _reservations(ctx, execution_id) == []
    await _transition(route, ctx, execution_id, "approved")
    assert free == [True] and len(await _reservations(ctx, execution_id)) == 2


async def test_a_deadlock_with_a_script_is_answered_as_try_again(manual_live, monkeypatch):
    """A script that does not take the field's lock first: PostgreSQL ends one of the two."""
    from api import irrigation_source_binding as binding

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    before = await _snapshot(ctx, execution_id)
    script = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    await script.execute("SET deadlock_timeout = '60s'")  # so the approval is the one ended
    change, inserted = script.transaction(), []
    original = binding.lock_field_water_sources

    async def then_the_script(conn, *args, **kw):
        await original(conn, *args, **kw)
        if inserted:
            return
        await change.start()
        await script.execute(
            "UPDATE irrigation_water_sources SET name='renamed' WHERE tenant_id=$1 AND id=$2",
            ctx["tenant"],
            ctx["source"],
        )
        inserted.append(
            asyncio.create_task(
                script.execute(
                    "INSERT INTO field_irrigation_source_assignments"
                    " (tenant_id, field_id, water_source_id, valid_from, status)"
                    " VALUES ($1, $2, $3, now(), 'retired')",
                    ctx["tenant"],
                    ctx["f1"],
                    ctx["source"],
                )
            )
        )
        await _until_waiting(inserted[0])

    monkeypatch.setattr(binding, "lock_field_water_sources", then_the_script)
    try:
        await _refused_for_now(_transition(route, ctx, execution_id, "approved"))
        assert await asyncio.wait_for(inserted[0], 10) == "INSERT 0 1"
        await change.rollback()
    finally:
        await script.close()
    assert await _snapshot(ctx, execution_id) == before


async def test_a_stop_a_confirmation_and_a_cancel_never_wait_for_the_source(
    manual_live, monkeypatch
):
    from api.irrigation_source_binding import lock_field_water_sources

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    running, waiting = await _execution(ctx, "f1"), await _execution(ctx, "f2")
    for execution_id, target in (
        (running, "approved"),
        (running, "started"),
        (waiting, "approved"),
    ):
        await _transition(route, ctx, execution_id, target)
    async with ctx["peer"].transaction():
        for field in sorted((ctx["f1"], ctx["f2"])):
            await lock_field_water_sources(ctx["peer"], ctx["tenant"], field)
        # Any wait on that lock would end in 503 after two seconds.
        await _transition(route, ctx, running, "stopped")
        confirmed = await _confirm(route, ctx, running, meter="450")
        await _transition(route, ctx, waiting, "cancelled")
    assert confirmed.aquifer_settlement["status"] == "settled"
    assert await _balance(ctx) == (Decimal("450"), Decimal("0"), Decimal("2050"))


async def test_a_start_behind_a_stuck_writer_says_so_and_changes_nothing(manual_live, monkeypatch):
    from api.irrigation_source_binding import lock_field_water_sources

    ctx = manual_live
    route = _install(monkeypatch, ctx)
    await _budget(ctx, "2500")
    execution_id = await _execution(ctx, "f1")
    await _transition(route, ctx, execution_id, "approved")
    before = await _snapshot(ctx, execution_id)
    async with ctx["peer"].transaction():
        await lock_field_water_sources(ctx["peer"], ctx["tenant"], ctx["f1"])
        status, detail = await asyncio.wait_for(_start_result(route, ctx, execution_id), 10)
    assert (status, detail["reason_code"]) == (503, "write_in_progress")
    assert await _snapshot(ctx, execution_id) == before
    assert await _start_result(route, ctx, execution_id) == (200, "started")
