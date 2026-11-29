"""Shared-aquifer budget — live PostgreSQL certification (v170 + v293, restricted role).

Every budget here is an explicitly DECLARED SYNTHETIC budget (``budget_kind =
'declared_synthetic'`` with ``synthetic:`` references, which v293 makes mandatory for that
kind). It certifies software behaviour, not any real aquifer share: a well pumping test is
never evidence of a shared-aquifer share, and real operation needs an approved budget.

Drives the REAL modules (``api.irrigation_source_binding`` (aquifer budget section) + the existing reservation adapter and
lifecycle) over the REAL tables as a NOSUPERUSER/NOBYPASSRLS role:

  * two wells on one aquifer cannot together exceed the shared share;
  * two concurrent reservations on different wells serialize on the aquifer lock;
  * settlement moves volume from reserved to used once, never both;
  * revoked, expired, re-versioned and undeclared-synthetic budgets block;
  * FORCE RLS isolates budgets between tenants;
  * the database itself refuses the forbidden shapes (negative controls);
  * both MPC routes pass the well gate only with approved periods covering the plan window.

Rows of kind ``approved`` use ``cert-fixture:`` references: they exercise the approved code
path and are not evidence of any real authority.

Requires (env), mirroring the IRR-F01 / H5.1 certification pattern:
  TEST_DATABASE_URL        — restricted app-role DSN (NOSUPERUSER, NOBYPASSRLS), TCP.
  TEST_DATABASE_ADMIN_URL  — owner DSN, used ONLY to seed projects, sources and nodes.
  AQUIFER_BUDGET_CERTIFICATION_REQUIRED=1 — every skip becomes a HARD failure.
The database must already have migrations through v293 applied.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.integration

CERTIFICATION_REQUIRED = os.getenv("AQUIFER_BUDGET_CERTIFICATION_REQUIRED") == "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

try:
    import asyncpg
except ImportError:  # pragma: no cover - driver presence is environment-dependent
    asyncpg = None
    if CERTIFICATION_REQUIRED:
        raise

APP_DSN = os.getenv("TEST_DATABASE_URL", "").strip()
_ADMIN_ENV = os.getenv("TEST_DATABASE_ADMIN_URL", "").strip()
ADMIN_DSN = _ADMIN_ENV or APP_DSN

HOUR = timedelta(hours=1)
# Tomorrow's UTC day: the quota period never rots into the past within a run.
PERIOD_START = (datetime.now(UTC) + timedelta(days=1)).replace(
    hour=0, minute=0, second=0, microsecond=0
)
PERIOD_END = PERIOD_START + timedelta(days=1)
VALID_FROM = datetime.now(UTC) - HOUR
VALID_TO = PERIOD_END + timedelta(days=2)
AQUIFER = "synthetic:aquifer-cert-a"
AUTHORITY = "synthetic:declared-test-budget"


def _skip_or_fail(reason: str) -> None:
    if CERTIFICATION_REQUIRED:
        pytest.fail(f"aquifer budget certification required but unavailable: {reason}")
    pytest.skip(reason)


def _modules():
    from api import irrigation_capacity_reservation as kernel
    from api import irrigation_reservation_adapter as adapter
    from api import irrigation_reservation_lifecycle as lifecycle
    from api import irrigation_source_binding as budget

    return budget, adapter, kernel, lifecycle


class _Port:
    async def request_dispatch(self, conn, **kw):
        return "aquifer-cert"

    async def mark_dispatch_failed(self, conn, **kw):
        return None


async def _scope(conn, tenant) -> None:
    await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant))


async def _seed_tenant(admin, tenant: UUID) -> dict:
    """Project, one well source with two wells, an unrelated well source, nodes and fields."""
    project, source, other_source = uuid4(), uuid4(), uuid4()
    await admin.execute(
        "INSERT INTO irrigation_projects (id, tenant_id, name) VALUES ($1,$2,'aquifer-cert')",
        project,
        tenant,
    )
    for sid, name in ((source, "aquifer-cert-src"), (other_source, "aquifer-cert-other")):
        await admin.execute(
            "INSERT INTO irrigation_water_sources (id, tenant_id, project_id, source_type, name) "
            "VALUES ($1,$2,$3,'well',$4)",
            sid,
            tenant,
            project,
            name,
        )
    for name in ("well-1", "well-2"):
        await admin.execute(
            "INSERT INTO irrigation_wells (tenant_id, water_source_id, name) VALUES ($1,$2,$3)",
            tenant,
            source,
            name,
        )
    nodes = {}
    for key, node_type in (("n1", "source"), ("n2", "source"), ("n3", "source"), ("nv", "valve")):
        nodes[key] = uuid4()
        await admin.execute(
            "INSERT INTO irrigation_hydraulic_nodes (id, tenant_id, project_id, node_type, "
            "elevation_m) VALUES ($1,$2,$3,$4,0)",
            nodes[key],
            tenant,
            project,
            node_type,
        )
    fields = {key: f"aq-{key}-{uuid4()}" for key in ("f1", "f2", "other")}
    for key, sid in (("f1", source), ("f2", source), ("other", other_source)):
        await admin.execute(
            "INSERT INTO field_irrigation_source_assignments "
            "(tenant_id, field_id, water_source_id, valid_from) VALUES ($1,$2,$3,$4)",
            tenant,
            fields[key],
            sid,
            VALID_FROM - timedelta(days=1),
        )
    return {
        "tenant": tenant,
        "project": project,
        "source": source,
        "other_source": other_source,
        **nodes,
        **fields,
    }


async def _insert_budget(
    conn,
    ctx,
    *,
    share: str = "2500",
    source: UUID | None = None,
    kind: str = "declared_synthetic",
    aquifer: str = AQUIFER,
    authority: str = AUTHORITY,
    version: str = "v1",
    valid_to: datetime = VALID_TO,
    period: tuple[datetime, datetime] = (PERIOD_START, PERIOD_END),
    seasonal: str | None = None,
    season: str = "cert-season",
) -> UUID:
    """Insert a budget row as the RESTRICTED role under the tenant's RLS scope."""
    await _scope(conn, ctx["tenant"])
    return await conn.fetchval(
        """
        INSERT INTO irrigation_water_allocations (
            tenant_id, water_source_id, season_id, valid_date, daily_allocation_m3,
            seasonal_allocation_m3, source, budget_kind, budget_authority_ref, budget_version,
            shared_resource_ref, budget_valid_from, budget_valid_to, quota_period,
            budget_approved_by, budget_approved_at
        ) VALUES ($1,$2,$3,$4,$5::numeric,$6::numeric,'aquifer-cert',$7,$8,$9,$10,$11,$12,
                  tstzrange($13,$14,'[)'),'aquifer-cert-fixture',$15)
        RETURNING id
        """,
        ctx["tenant"],
        source or ctx["source"],
        season,
        period[0].date(),
        share,
        seasonal,
        kind,
        authority,
        version,
        aquifer,
        VALID_FROM,
        valid_to,
        period[0],
        period[1],
        VALID_FROM,
    )


@pytest.fixture
async def live():
    if asyncpg is None:
        _skip_or_fail("asyncpg not installed")
    if not APP_DSN:
        _skip_or_fail("TEST_DATABASE_URL unset")
    if not _ADMIN_ENV and CERTIFICATION_REQUIRED:
        _skip_or_fail("TEST_DATABASE_ADMIN_URL unset — certification needs a distinct admin DSN")
    try:
        app = await asyncpg.connect(APP_DSN, statement_cache_size=0)
    except Exception as exc:  # noqa: BLE001
        _skip_or_fail(f"PostgreSQL unavailable: {type(exc).__name__}")
        return
    flags = await app.fetchrow(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )
    if flags is None or flags["rolsuper"] or flags["rolbypassrls"]:
        await app.close()
        _skip_or_fail("connect as a NOSUPERUSER/NOBYPASSRLS app role to certify RLS")
    has_column = await app.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'irrigation_water_allocations' AND column_name = 'quota_period')"
    )
    if not has_column:
        await app.close()
        _skip_or_fail("irrigation_water_allocations.quota_period absent — migrate to v293 first")
    admin = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    try:
        ctx = await _seed_tenant(admin, uuid4())
        ctx["app"], ctx["admin"] = app, admin
        # Budget rows are never deleted (v293) and reservation rows are RESTRICT-referenced;
        # this random, RLS-isolated tenant's rows are left behind, as in the IRR-F01 gate.
        yield ctx
    finally:
        await admin.close()
        await app.close()


async def _reserve(
    conn,
    ctx,
    *,
    node_key: str,
    field_key: str,
    start: datetime,
    flow: str,
    ref: str,
    hours: int = 1,
    expected_budget_digest: str | None = None,
    allow_synthetic: bool = True,
    extra_budgeted_node: str | None = None,
):
    budget, adapter, kernel, _ = _modules()
    end = start + hours * HOUR
    if expected_budget_digest is None:
        # Plan first, on the reserving connection: the resolver demands the planned digest.
        await _scope(conn, ctx["tenant"])
        plan = await budget.remaining_aquifer_allocation(
            conn, tenant_id=str(ctx["tenant"]), field_id=ctx[field_key], start=start, end=end
        )
        expected_budget_digest = plan.budget_digest if plan is not None else "no-plan"
    resolver = budget.aquifer_period_budget_resolver(
        tenant_id=str(ctx["tenant"]),
        field_id=ctx[field_key],
        start=start,
        end=end,
        expected_budget_digest=expected_budget_digest,
        allow_synthetic=allow_synthetic,
    )
    resources = [
        adapter.ResourceRequest(
            ctx[node_key],
            kernel.ResourcePolicy.SHARED_CAPACITY,
            Decimal(flow),
            Decimal("100000"),
            requires_period_volume_budget=True,
        )
    ]
    if extra_budgeted_node:
        resources.append(
            adapter.ResourceRequest(
                ctx[extra_budgeted_node],
                kernel.ResourcePolicy.SHARED_CAPACITY,
                Decimal(flow),
                Decimal("100000"),
                requires_period_volume_budget=True,
            )
        )
    return await adapter.reserve_and_request_dispatch_db(
        conn,
        tenant_id=ctx["tenant"],
        project_id=ctx["project"],
        requested_start=start,
        requested_end=end,
        resources=resources,
        execution_ref_type="manual_execution",
        execution_ref_id=ref,
        idempotency_key=ref,
        calculation_model_version="aquifer-cert",
        execution_port=_Port(),
        correlation_id=ctx["tenant"],
        resolve_period_volume_budget=resolver,
    )


async def _view(ctx, field_key="f1", start=None, end=None):
    budget, *_ = _modules()
    start = start or PERIOD_START + 6 * HOUR
    await _scope(ctx["app"], ctx["tenant"])
    return await budget.remaining_aquifer_allocation(
        ctx["app"],
        tenant_id=str(ctx["tenant"]),
        field_id=ctx[field_key],
        start=start,
        end=end or start + HOUR,
    )


async def test_two_wells_of_one_aquifer_cannot_exceed_the_shared_share(live):
    """Each well alone fits 2500 m³; together they would draw 3000 m³ from one aquifer."""
    _, adapter, _, _ = _modules()
    app = live["app"]
    await _insert_budget(app, live)

    view = await _view(live)
    assert view is not None and view.budget_kind == "declared_synthetic"
    assert view.operational_authority is False
    assert (view.share_m3, view.used_m3, view.unsettled_reserved_m3) == (
        Decimal("2500"),
        Decimal("0"),
        Decimal("0"),
    )
    # Both fields hang off the same water source: the same budget, version and aquifer.
    other = await _view(live, field_key="f2")
    assert other.budget_digest == view.budget_digest and other.shared_resource_id == AQUIFER

    async with app.transaction():
        await _reserve(
            app,
            live,
            node_key="n1",
            field_key="f1",
            start=PERIOD_START + HOUR,
            flow="1500",
            ref="well-1-a",
        )
    with pytest.raises(adapter.CapacityNotAdmissible) as refused:
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n2",
                field_key="f2",
                start=PERIOD_START + 3 * HOUR,
                flow="1500",
                ref="well-2-a",
            )
    assert refused.value.admission.blocking_code == "PERIOD_VOLUME_EXCEEDED"
    # Peak flow on the second well's node is untouched: the refusal is the shared volume.
    assert refused.value.admission.peak_existing_flow_m3h == 0

    view = await _view(live, field_key="f2")
    assert view.unsettled_reserved_m3 == Decimal("1500")
    assert view.remaining_m3 == Decimal("1000")
    async with app.transaction():
        await _reserve(
            app,
            live,
            node_key="n2",
            field_key="f2",
            start=PERIOD_START + 3 * HOUR,
            flow="1000",
            ref="well-2-b",
        )
    assert (await _view(live)).remaining_m3 == Decimal("0")


async def test_an_aquifer_share_is_charged_only_at_a_source_node(live):
    """A valve, zone or junction node never carries the aquifer budget; nothing is written."""
    app = live["app"]
    await _insert_budget(app, live)
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_NODE_NOT_SOURCE$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="nv",
                field_key="f1",
                start=PERIOD_START + HOUR,
                flow="10",
                ref="valve-budgeted",
            )
    await _scope(app, live["tenant"])
    assert await app.fetchval("SELECT count(*) FROM irrigation_resource_reservations") == 0


async def test_two_budgeted_nodes_of_one_request_are_refused_before_any_write(live):
    app = live["app"]
    await _insert_budget(app, live)
    with pytest.raises(ValueError, match="^SHARED_RESOURCE_BUDGET_DUPLICATED$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n1",
                field_key="f1",
                start=PERIOD_START + HOUR,
                flow="10",
                ref="dup",
                extra_budgeted_node="n2",
            )
    await _scope(app, live["tenant"])
    assert await app.fetchval("SELECT count(*) FROM irrigation_resource_reservations") == 0
    assert await app.fetchval("SELECT count(*) FROM hydraulic_capacity_evaluations") == 0


@pytest.mark.parametrize("holder_commits", [True, False], ids=["commit", "rollback"])
async def test_concurrent_reservations_on_two_wells_serialize_on_the_aquifer(live, holder_commits):
    """Different nodes take no common node lock; only the aquifer lock orders them."""
    _, adapter, _, _ = _modules()
    first = live["app"]
    await _insert_budget(first, live)
    second = await asyncpg.connect(APP_DSN, statement_cache_size=0)

    async def contender():
        async with second.transaction(isolation="read_committed"):
            return await _reserve(
                second,
                live,
                node_key="n2",
                field_key="f2",
                start=PERIOD_START + 5 * HOUR,
                flow="1500",
                ref="contender",
            )

    task = None
    try:
        tx = first.transaction(isolation="read_committed")
        await tx.start()
        try:
            await _reserve(
                first,
                live,
                node_key="n1",
                field_key="f1",
                start=PERIOD_START + HOUR,
                flow="1500",
                ref="holder",
            )
            task = asyncio.create_task(contender())
            async with asyncio.timeout(10):
                while not await first.fetchval(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))",
                    second.get_server_pid(),
                ):
                    assert not task.done(), "contender finished before the holder released"
                    await asyncio.sleep(0.01)
        except BaseException:
            await tx.rollback()
            raise
        if holder_commits:
            await tx.commit()
            with pytest.raises(adapter.CapacityNotAdmissible) as refused:
                await asyncio.wait_for(task, timeout=10)
            assert refused.value.admission.blocking_code == "PERIOD_VOLUME_EXCEEDED"
        else:
            await tx.rollback()
            await asyncio.wait_for(task, timeout=10)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await second.close()

    await _scope(first, live["tenant"])
    kept = "holder" if holder_commits else "contender"
    assert [
        r["idempotency_key"]
        for r in await first.fetch("SELECT idempotency_key FROM irrigation_resource_reservations")
    ] == [kept]
    assert (await _view(live)).unsettled_reserved_m3 == Decimal("1500")


async def test_settlement_counts_consumption_once(live):
    budget, adapter, _, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    await _insert_budget(app, live)
    async with app.transaction():
        outcome = await _reserve(
            app,
            live,
            node_key="n1",
            field_key="f1",
            start=PERIOD_START + HOUR,
            flow="1000",
            ref="settle-a",
        )
    reservation = UUID(outcome.reservation_ids[0])

    # A reservation that never ran cannot carry proven use.
    with pytest.raises(ValueError, match="^AQUIFER_SETTLEMENT_REQUIRES_ACTIVE$"):
        async with app.transaction():
            await budget.settle_aquifer_reservation(
                app, tenant_id=str(tenant), reservation_id=reservation, proven_m3=Decimal("900")
            )
    async with app.transaction():
        await _scope(app, tenant)
        await lifecycle.transition(
            app, tenant_id=tenant, reservation_id=reservation, target_state="active"
        )
    view = await _view(live)
    assert (view.used_m3, view.unsettled_reserved_m3, view.remaining_m3) == (
        Decimal("0"),
        Decimal("1000"),
        Decimal("1500"),
    )

    # Proven use above the share is refused, and nothing moves.
    with pytest.raises(ValueError, match="^AQUIFER_PROVEN_USE_EXCEEDS_SHARE$"):
        async with app.transaction():
            await budget.settle_aquifer_reservation(
                app, tenant_id=str(tenant), reservation_id=reservation, proven_m3=Decimal("2501")
            )
    assert (await _view(live)).unsettled_reserved_m3 == Decimal("1000")

    async with app.transaction():
        settled = await budget.settle_aquifer_reservation(
            app, tenant_id=str(tenant), reservation_id=reservation, proven_m3=Decimal("900")
        )
    assert settled.used_m3_after == Decimal("900")
    view = await _view(live)
    assert (view.used_m3, view.unsettled_reserved_m3, view.remaining_m3) == (
        Decimal("900"),
        Decimal("0"),
        Decimal("1600"),
    )
    await _scope(app, tenant)
    assert (
        await app.fetchval(
            "SELECT state FROM irrigation_resource_reservations WHERE reservation_id=$1",
            reservation,
        )
        == "released"
    )

    # A second settlement of the same reservation is refused; use stays 900.
    with pytest.raises(ValueError, match="^AQUIFER_SETTLEMENT_REQUIRES_ACTIVE$"):
        async with app.transaction():
            await budget.settle_aquifer_reservation(
                app, tenant_id=str(tenant), reservation_id=reservation, proven_m3=Decimal("900")
            )
    assert (await _view(live)).used_m3 == Decimal("900")

    # The released volume is free again, but only up to share − proven use.
    with pytest.raises(adapter.CapacityNotAdmissible):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n2",
                field_key="f2",
                start=PERIOD_START + 4 * HOUR,
                flow="1600.0001",
                ref="settle-over",
            )
    async with app.transaction():
        await _reserve(
            app,
            live,
            node_key="n2",
            field_key="f2",
            start=PERIOD_START + 4 * HOUR,
            flow="1600",
            ref="settle-fit",
        )


async def test_revoked_expired_versioned_and_synthetic_budgets_block(live):
    budget, adapter, _, _ = _modules()
    app, tenant = live["app"], live["tenant"]
    await _insert_budget(app, live)
    planned = await _view(live)

    # Synthetic budgets never reach dispatch without an explicit declaration.
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_SYNTHETIC_NOT_OPERATIONAL$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n1",
                field_key="f1",
                start=PERIOD_START + HOUR,
                flow="10",
                ref="undeclared",
                allow_synthetic=False,
            )

    # A new version after planning is caught at reservation time.
    await _scope(app, tenant)
    await app.execute(
        "UPDATE irrigation_water_allocations SET daily_allocation_m3 = 2000, budget_version='v2' "
        "WHERE shared_resource_ref = $1",
        AQUIFER,
    )
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_VERSION_CHANGED$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n1",
                field_key="f1",
                start=PERIOD_START + HOUR,
                flow="10",
                ref="stale-plan",
                expected_budget_digest=planned.budget_digest,
            )
    replanned = await _view(live)
    assert replanned.budget_version == "v2" and replanned.share_m3 == Decimal("2000")
    async with app.transaction():
        await _reserve(
            app,
            live,
            node_key="n1",
            field_key="f1",
            start=PERIOD_START + HOUR,
            flow="10",
            ref="fresh-plan",
            expected_budget_digest=replanned.budget_digest,
        )

    # Revocation: the read returns None and the reservation path refuses.
    async with app.transaction():
        revoked = await budget.revoke_aquifer_budget(
            app,
            tenant_id=str(tenant),
            shared_resource_id=AQUIFER,
            budget_version="v2",
            reason="certification: declared synthetic budget withdrawn",
        )
    assert revoked == 1
    assert await _view(live) is None
    with pytest.raises(ValueError, match="^PERIOD_VOLUME_BUDGET_REQUIRED$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n1",
                field_key="f1",
                start=PERIOD_START + 2 * HOUR,
                flow="10",
                ref="after-revocation",
            )

    # Expiry: a budget whose validity ends inside the window does not cover it.
    later = (PERIOD_END, PERIOD_END + timedelta(days=1))
    await _insert_budget(
        app,
        live,
        aquifer="synthetic:aquifer-cert-expiring",
        period=later,
        valid_to=PERIOD_END + 2 * HOUR,
    )
    assert await _view(live, start=PERIOD_END, end=PERIOD_END + HOUR) is not None
    assert await _view(live, start=PERIOD_END + HOUR, end=PERIOD_END + 3 * HOUR) is None
    with pytest.raises(ValueError, match="^PERIOD_VOLUME_BUDGET_REQUIRED$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n1",
                field_key="f1",
                start=PERIOD_END + 2 * HOUR,
                flow="10",
                ref="after-expiry",
            )
    # A window that crosses a quota period has no single version.
    assert await _view(live, start=PERIOD_END - HOUR, end=PERIOD_END + HOUR) is None


async def test_approved_budget_reaches_dispatch_without_the_synthetic_flag(live):
    """Control for the synthetic refusal: only the budget kind differs."""
    app = live["app"]
    await _insert_budget(
        app,
        live,
        kind="approved",
        aquifer="cert-fixture:aquifer-not-real",
        authority="cert-fixture:no-real-authority",
    )
    view = await _view(live)
    assert view.operational_authority is True
    async with app.transaction():
        outcome = await _reserve(
            app,
            live,
            node_key="n1",
            field_key="f1",
            start=PERIOD_START + HOUR,
            flow="10",
            ref="approved",
            allow_synthetic=False,
            expected_budget_digest=view.budget_digest,
        )
    assert len(outcome.reservation_ids) == 1


async def test_read_contract_refuses_naive_times_and_ambiguous_fields(live):
    budget, *_ = _modules()
    app, tenant = live["app"], live["tenant"]
    await _insert_budget(app, live)
    naive = PERIOD_START.replace(tzinfo=None) + HOUR
    with pytest.raises(ValueError, match="^AQUIFER_TIMESTAMP_UNZONED$"):
        await budget.remaining_aquifer_allocation(
            app, tenant_id=str(tenant), field_id=live["f1"], start=naive, end=naive + HOUR
        )
    with pytest.raises(ValueError, match="^AQUIFER_TIMESTAMP_UNZONED$"):
        budget.aquifer_period_budget_resolver(
            tenant_id=str(tenant),
            field_id=live["f1"],
            start=naive,
            end=naive + HOUR,
            expected_budget_digest="planned",
        )
    with pytest.raises(ValueError, match="^AQUIFER_WINDOW_INVALID$"):
        await _view(live, start=PERIOD_START + HOUR, end=PERIOD_START + HOUR)
    # The caller's connection must already be scoped to the tenant it asks about.
    await _scope(app, uuid4())
    with pytest.raises(ValueError, match="^AQUIFER_TENANT_SCOPE_REQUIRED$"):
        await budget.remaining_aquifer_allocation(
            app,
            tenant_id=str(tenant),
            field_id=live["f1"],
            start=PERIOD_START + HOUR,
            end=PERIOD_START + 2 * HOUR,
        )
    # A field without a well source has no aquifer budget at all.
    assert await _view(live, field_key="other") is None
    # A field drawing on two well sources is ambiguous, never summed.
    await live["admin"].execute(
        "INSERT INTO field_irrigation_source_assignments "
        "(tenant_id, field_id, water_source_id, valid_from) VALUES ($1,$2,$3,$4)",
        tenant,
        live["f1"],
        live["other_source"],
        VALID_FROM,
    )
    with pytest.raises(budget.AquiferBudgetUnresolvable, match="AQUIFER_MULTIPLE_WELL_SOURCES"):
        await _view(live)


async def test_budget_requires_continuous_well_source_binding(live):
    budget, *_ = _modules()
    app, admin, tenant = live["app"], live["admin"], live["tenant"]
    await _insert_budget(
        app,
        live,
        kind="approved",
        aquifer="cert-fixture:aquifer",
        authority="cert-fixture:authority",
    )
    start = PERIOD_START + HOUR
    end = start + 4 * HOUR
    update = (
        "UPDATE field_irrigation_source_assignments SET valid_from = $3, valid_to = $4 "
        "WHERE tenant_id = $1 AND field_id = $2"
    )
    for valid_from, valid_to in (
        (start + HOUR, end),
        (start, end - HOUR),
    ):
        await admin.execute(update, tenant, live["f1"], valid_from, valid_to)
        with pytest.raises(
            budget.AquiferBudgetUnresolvable, match="AQUIFER_WELL_SOURCE_WINDOW_INCOMPLETE"
        ):
            await _view(live, start=start, end=end)
        assert (
            await budget.approved_aquifer_plan_budget(
                app, tenant_id=str(tenant), field_id=live["f1"], start=start, end=end
            )
            is None
        )

    # Separate assignments to the same source may cover the entire window, but
    # a gap must not be silently bridged by a budget that covers the whole period.
    await admin.execute(update, tenant, live["f1"], start, start + HOUR)
    second = await admin.fetchval(
        "INSERT INTO field_irrigation_source_assignments "
        "(tenant_id, field_id, water_source_id, valid_from, valid_to) "
        "VALUES ($1,$2,$3,$4,$5) RETURNING id",
        tenant,
        live["f1"],
        live["source"],
        start + 2 * HOUR,
        end,
    )
    with pytest.raises(
        budget.AquiferBudgetUnresolvable, match="AQUIFER_WELL_SOURCE_WINDOW_INCOMPLETE"
    ):
        await _view(live, start=start, end=end)
    await admin.execute(
        "UPDATE field_irrigation_source_assignments SET valid_from = $2 WHERE id = $1",
        second,
        start + HOUR,
    )
    assert await _view(live, start=start, end=end) is not None
    assert (
        await budget.approved_aquifer_plan_budget(
            app, tenant_id=str(tenant), field_id=live["f1"], start=start, end=end
        )
        is not None
    )


async def test_budgets_are_tenant_isolated_under_rls(live):
    budget, *_ = _modules()
    app, admin, tenant = live["app"], live["admin"], live["tenant"]
    row = await _insert_budget(app, live)
    other_ctx = await _seed_tenant(admin, uuid4())
    other = other_ctx["tenant"]

    # The other tenant sees no budget row and cannot change one.
    await _scope(app, other)
    assert await app.fetchval("SELECT count(*) FROM irrigation_water_allocations") == 0
    status = await app.execute(
        "UPDATE irrigation_water_allocations SET budget_revoked_at = now(), "
        "budget_revocation_reason = 'cross-tenant' WHERE id = $1",
        row,
    )
    assert status == "UPDATE 0"
    assert (
        await budget.remaining_aquifer_allocation(
            app,
            tenant_id=str(other),
            field_id=live["f1"],
            start=PERIOD_START + HOUR,
            end=PERIOD_START + 2 * HOUR,
        )
        is None
    )
    # WITH CHECK: a row for tenant A cannot be written under tenant B's scope.
    with pytest.raises(asyncpg.PostgresError) as denied:
        await app.execute(
            "INSERT INTO irrigation_water_allocations (tenant_id, water_source_id, season_id, "
            "valid_date, daily_allocation_m3) VALUES ($1,$2,'x',$3,1)",
            tenant,
            live["source"],
            PERIOD_START.date(),
        )
    assert denied.value.sqlstate == "42501"
    # The same aquifer reference in another tenant is a different budget, not a collision.
    await _insert_budget(app, other_ctx)
    assert (await _view(live)).budget_id == str(row)
    await _scope(app, tenant)
    assert await app.fetchval("SELECT count(*) FROM irrigation_water_allocations") == 1


async def _refused(conn, sql: str, *args, sqlstate: str) -> None:
    with pytest.raises(asyncpg.PostgresError) as exc:
        async with conn.transaction():
            await conn.execute(sql, *args)
    assert exc.value.sqlstate == sqlstate, exc.value


async def test_database_refuses_forbidden_budget_shapes(live):
    """Negative controls: each statement is refused by v170/v293, not by Python."""
    app, tenant = live["app"], live["tenant"]
    row = await _insert_budget(app, live)

    async def bad_insert(**overrides):
        with pytest.raises(asyncpg.PostgresError) as exc:
            async with app.transaction():
                await _insert_budget(app, live, **overrides)
        return exc.value.sqlstate

    # The same aquifer cannot be granted again through the other well source.
    assert await bad_insert(source=live["other_source"]) == "23P01"
    # ...nor under a case or whitespace variant of its reference: the reference is canonical,
    # so the exclusion constraint and the aquifer lock see one identity per aquifer.
    for variant in ("synthetic:Aquifer-Cert-A", "synthetic:aquifer-cert-a ", "synthetic:aq uifer"):
        assert await bad_insert(source=live["other_source"], aquifer=variant) == "23514"
    # One source cannot hold two budgets for one instant, even for another aquifer.
    assert await bad_insert(aquifer="synthetic:aquifer-cert-b", season="other-season") == "23P01"
    # Synthetic and approved references cannot be mixed up.
    assert await bad_insert(aquifer="aquifer-a", source=live["other_source"]) == "23514"
    assert (
        await bad_insert(kind="approved", aquifer="synthetic:x", source=live["other_source"])
        == "23514"
    )
    # An approved row must not carry even ONE synthetic reference (credit: #1683).
    for authority, aquifer in (
        ("synthetic:authority", "cert-fixture:aquifer"),
        ("cert-fixture:authority", "synthetic:aquifer"),
    ):
        assert (
            await bad_insert(
                kind="approved", authority=authority, aquifer=aquifer, source=live["other_source"]
            )
            == "23514"
        )
    # A budget row has an explicit, bounded period, a validity and no seasonal pair.
    later = (PERIOD_END, PERIOD_END + timedelta(hours=26))
    assert await bad_insert(period=later, aquifer="synthetic:long") == "23514"
    assert (
        await bad_insert(
            period=(PERIOD_END, PERIOD_END + timedelta(days=1)),
            aquifer="synthetic:seasonal",
            seasonal="9000",
        )
        == "23514"
    )
    assert (
        await bad_insert(
            period=(PERIOD_END, PERIOD_END + timedelta(days=1)),
            aquifer="synthetic:inverted",
            valid_to=VALID_FROM - HOUR,
        )
        == "23514"
    )

    await _scope(app, tenant)
    update = "UPDATE irrigation_water_allocations SET {} WHERE id = $1"
    # Material changes need a new version.
    await _refused(app, update.format("daily_allocation_m3 = 9999"), row, sqlstate="55000")
    await _refused(
        app, update.format("shared_resource_ref = 'synthetic:moved'"), row, sqlstate="55000"
    )
    # Re-versioning may revise quota/validity, never move the accounting identity.
    # Otherwise reservations remain charged to the old aquifer and a fresh row could
    # grant its whole share again; settlement also looks up the original period.
    for change in (
        "shared_resource_ref = 'synthetic:moved', budget_version = 'v2'",
        "quota_period = tstzrange(lower(quota_period) + interval '1 hour', "
        "upper(quota_period) + interval '1 hour', '[)'), budget_version = 'v2'",
        "water_source_id = $2, budget_version = 'v2'",
        "budget_kind = 'approved', budget_authority_ref = 'cert-fixture:authority', "
        "shared_resource_ref = 'cert-fixture:aquifer', budget_version = 'v2'",
    ):
        args = (row, live["other_source"]) if "$2" in change else (row,)
        await _refused(app, update.format(change), *args, sqlstate="55000")
    # Proven use never exceeds the share (v170) and never decreases (v293).
    await _refused(app, update.format("daily_used_m3 = 2501"), row, sqlstate="23514")
    await app.execute(update.format("daily_used_m3 = 100"), row)
    await _refused(app, update.format("daily_used_m3 = 50"), row, sqlstate="55000")
    # A budget row is neither demoted nor deleted.
    await _refused(
        app,
        update.format(
            "budget_kind = NULL, budget_authority_ref = NULL, budget_version = NULL, "
            "shared_resource_ref = NULL, budget_valid_from = NULL, budget_valid_to = NULL, "
            "quota_period = NULL, budget_approved_by = NULL, budget_approved_at = NULL"
        ),
        row,
        sqlstate="55000",
    )
    # The trigger refuses deletion even for the owner role (which bypasses RLS, not triggers);
    # where the app role holds DELETE (CI grants it) the same trigger refuses it there too.
    delete = "DELETE FROM irrigation_water_allocations WHERE id = $1"
    await _refused(live["admin"], delete, row, sqlstate="55000")
    if await app.fetchval(
        "SELECT has_table_privilege(current_user, 'irrigation_water_allocations', 'DELETE')"
    ):
        await _refused(app, delete, row, sqlstate="55000")
    # Revocation needs a reason and is one-way within a version.
    await _refused(app, update.format("budget_revoked_at = now()"), row, sqlstate="23514")
    await app.execute(
        update.format("budget_revoked_at = now(), budget_revocation_reason = 'cert'"), row
    )
    await _refused(
        app,
        update.format("budget_revoked_at = NULL, budget_revocation_reason = NULL"),
        row,
        sqlstate="55000",
    )
    # Proven use drawn before revocation can still be recorded.
    await app.execute(update.format("daily_used_m3 = 150"), row)
    # Reinstatement is a new version, and keeps the recorded use.
    await app.execute(
        update.format(
            "budget_revoked_at = NULL, budget_revocation_reason = NULL, budget_version = 'v2'"
        ),
        row,
    )
    assert (await _view(live)).used_m3 == Decimal("150")
    # A revoked row still occupies its aquifer and period: no fresh row with zero use.
    await app.execute(
        update.format("budget_revoked_at = now(), budget_revocation_reason = 'cert-2'"), row
    )
    assert await bad_insert(source=live["other_source"]) == "23P01"


async def test_mpc_paths_read_the_approved_share_and_keep_the_block_without_it(live, monkeypatch):
    """IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01 wiring, on the real tables and HTTP routes.

    A well field with approved budget rows over the plan window passes the shared-aquifer gate
    of BOTH MPC paths (so the canonical-state error of this location-less field surfaces); a
    well field with only a declared synthetic budget, or a window that runs past the last
    approved period, stays blocked with ``AQUIFER_ALLOCATION_UNVERIFIED``.
    """
    from types import SimpleNamespace

    from api import irrigation_source_binding as budget
    from api import main as platform
    from api.routers import irrigation_mpc as route
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    app, admin, tenant = live["app"], live["admin"], live["tenant"]
    today = PERIOD_START - timedelta(days=1)
    for day, share in enumerate(("900", "400", "700")):
        start = today + timedelta(days=day)
        await _insert_budget(
            app,
            live,
            share=share,
            kind="approved",
            aquifer="cert-fixture:aquifer-mpc-wiring",
            authority="cert-fixture:no-real-authority",
            version=f"v{day}",
            period=(start, start + timedelta(days=1)),
        )
    await _insert_budget(app, live, source=live["other_source"], aquifer="synthetic:aquifer-mpc")

    now = datetime.now(UTC)
    await _scope(app, tenant)
    plan = await budget.approved_aquifer_plan_budget(
        app, tenant_id=str(tenant), field_id=live["f1"], start=now, end=now + timedelta(days=2)
    )
    assert plan is not None and plan.operational_authority is True
    assert plan.remaining_m3 == Decimal("400")
    assert [p.budget_version for p in plan.periods] == ["v0", "v1", "v2"]
    # The second well of the same source reads the same rows and versions.
    twin = await budget.approved_aquifer_plan_budget(
        app, tenant_id=str(tenant), field_id=live["f2"], start=now, end=now + timedelta(days=2)
    )
    assert [p.budget_digest for p in twin.periods] == [p.budget_digest for p in plan.periods]
    # Past the last approved period, and a synthetic-only source, are no operational budget.
    beyond = now + timedelta(days=4)
    assert (
        await budget.approved_aquifer_plan_budget(
            app, tenant_id=str(tenant), field_id=live["f1"], start=now, end=beyond
        )
        is None
    )
    synthetic = await budget.aquifer_plan_budget(
        app, tenant_id=str(tenant), field_id=live["other"], start=now, end=now + timedelta(days=2)
    )
    assert synthetic is None or synthetic.operational_authority is False
    assert (
        await budget.approved_aquifer_plan_budget(
            app, tenant_id=str(tenant), field_id=live["other"], start=now, end=now + HOUR
        )
        is None
    )

    for key in ("f1", "other"):
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            live[key],
            str(tenant),
        )
    pool = await asyncpg.create_pool(APP_DSN, min_size=1, max_size=2, statement_cache_size=0)
    try:
        monkeypatch.setattr(platform, "_DB_POOL", pool)
        api = FastAPI()
        api.include_router(route.router)
        api.dependency_overrides[route.get_current_user] = lambda: SimpleNamespace(
            tenant_id=str(tenant), user_id=1, role="owner"
        )
        transport = ASGITransport(app=api, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:

            async def post(key, endpoint, payload):
                return await client.post(
                    f"/api/v1/fields/{live[key]}/irrigation/mpc/{endpoint}", json=payload
                )

            for endpoint, payload in (
                ("recommendation", {"horizon_days": 1}),
                ("hourly-recommendation", {"horizon_hours": 24, "persist": False}),
            ):
                # Budgeted well: the gate passes, so the field's own missing location shows.
                passed = await post("f1", endpoint, payload)
                assert passed.status_code == 422, (endpoint, passed.text)
                assert "lat/lon" in passed.json()["detail"]
                # Synthetic-only well: the gate still blocks before any other error.
                blocked = await post("other", endpoint, payload)
                assert blocked.status_code == 200, (endpoint, blocked.text)
                assert blocked.json()["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
            # A daily horizon beyond the approved periods keeps the block.
            long = await post("f1", "recommendation", {"horizon_days": 7})
            assert long.status_code == 200 and long.json()["reason"] == (
                "AQUIFER_ALLOCATION_UNVERIFIED"
            )
    finally:
        await pool.close()
