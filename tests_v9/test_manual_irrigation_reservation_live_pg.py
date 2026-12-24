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
) -> str:
    """One authoritative manual plan and its execution, seeded as the owner writes them."""
    admin, tenant = ctx["admin"], ctx["tenant"]
    plan = f"xplan-{uuid4()}"
    plan_digest = uuid4().hex + uuid4().hex
    valid_from, valid_until = ctx["now"] - HOUR, ctx["now"] + 5 * HOUR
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

    async def plan_state(plan_id, *, tenant_id=None):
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
        "started_at": ctx["now"] - 30 * timedelta(minutes=1),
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
                    **first.model_dump(exclude={"aquifer_settlement"}),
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
