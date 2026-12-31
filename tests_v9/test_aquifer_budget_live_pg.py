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
path and are not evidence of any real authority. Since v296 (O1) they are written by a temporary
login that is a member of ``sahool_water_budget_approver``; the restricted app role is refused.

Requires (env), mirroring the IRR-F01 / H5.1 certification pattern:
  TEST_DATABASE_URL        — restricted app-role DSN (NOSUPERUSER, NOBYPASSRLS), TCP.
  TEST_DATABASE_ADMIN_URL  — owner DSN, used ONLY to seed projects, sources and nodes.
  AQUIFER_BUDGET_CERTIFICATION_REQUIRED=1 — every skip becomes a HARD failure.
The database must already have migrations through v297 applied.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.integration

CERTIFICATION_REQUIRED = os.getenv("AQUIFER_BUDGET_CERTIFICATION_REQUIRED") == "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

from api.canonical_hydraulic_capability import PRODUCT_VERSION as HYDRAULIC_VERSION  # noqa: E402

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
APPROVER_GROUP = "sahool_water_budget_approver"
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
    # v297 (O7): a source node names the water source it draws on. n1/n2 are the wells of
    # ``source``; n3 belongs to ``other_source`` in the same project; n4 is left unbound.
    for key, node_type, bound in (
        ("n1", "source", source),
        ("n2", "source", source),
        ("n3", "source", other_source),
        ("n4", "source", None),
        ("nv", "valve", None),
    ):
        nodes[key] = uuid4()
        await admin.execute(
            "INSERT INTO irrigation_hydraulic_nodes (id, tenant_id, project_id, node_type, "
            "elevation_m, water_source_id) VALUES ($1,$2,$3,$4,0,$5)",
            nodes[key],
            tenant,
            project,
            node_type,
            bound,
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
    valid_from: datetime = VALID_FROM,
    valid_to: datetime = VALID_TO,
    period: tuple[datetime, datetime] = (PERIOD_START, PERIOD_END),
    seasonal: str | None = None,
    season: str = "cert-season",
) -> UUID:
    """Insert a budget row under the tenant's RLS scope.

    Synthetic rows go through the RESTRICTED app role. Approved rows go through the approver
    login (v296): the app role may no longer write them.
    """
    if kind == "approved" and conn is ctx.get("app"):
        conn = ctx["approver"]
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
        valid_from,
        valid_to,
        period[0],
        period[1],
        valid_from,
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
    has_approver_guard = await app.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = "
        "'trg_water_allocation_budget_guard_approver')"
    )
    if not has_approver_guard:
        await app.close()
        _skip_or_fail("trg_water_allocation_budget_guard_approver absent — migrate to v296 first")
    admin = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    login = f"aquifer_approver_{uuid4().hex[:12]}"
    approver = None
    try:
        dbname = await admin.fetchval("SELECT current_database()")
        password = await _provision_approver_login(admin, login, dbname)
        approver = await asyncpg.connect(
            _with_credentials(ADMIN_DSN, login, password), statement_cache_size=0
        )
        ctx = await _seed_tenant(admin, uuid4())
        ctx["app"], ctx["admin"], ctx["approver"] = app, admin, approver
        # Budget rows are never deleted (v293) and reservation rows are RESTRICT-referenced;
        # this random, RLS-isolated tenant's rows are left behind, as in the IRR-F01 gate.
        yield ctx
    finally:
        if approver is not None:
            await approver.close()
        await _drop_approver_login(admin, login, dbname)
        await admin.close()
        await app.close()


def _with_credentials(dsn: str, user: str, password: str) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "localhost"
    if ":" in host:  # urlsplit drops the brackets of an IPv6 literal; the netloc needs them back.
        host = f"[{host}]"
    netloc = f"{quote(user)}:{quote(password)}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


async def _provision_approver_login(admin, login: str, dbname: str) -> str:
    """The v296 group role as provision_water_budget_approver.psql creates it, plus one
    temporary NOSUPERUSER/NOBYPASSRLS login that is its only member for this test."""
    await admin.execute(
        f"""DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APPROVER_GROUP}') THEN
                CREATE ROLE {APPROVER_GROUP} NOLOGIN NOINHERIT;
            END IF;
        END $$"""
    )
    await admin.execute(f"GRANT USAGE ON SCHEMA public TO {APPROVER_GROUP}")
    await admin.execute(
        f"GRANT SELECT, INSERT, UPDATE ON irrigation_water_allocations TO {APPROVER_GROUP}"
    )
    await admin.execute(f"GRANT SELECT ON irrigation_water_sources TO {APPROVER_GROUP}")
    password = secrets.token_hex(16)
    await admin.execute(
        f"CREATE ROLE {login} LOGIN PASSWORD '{password}' NOSUPERUSER NOBYPASSRLS INHERIT "
        f"IN ROLE {APPROVER_GROUP}"
    )
    await admin.execute(f'GRANT CONNECT ON DATABASE "{dbname}" TO {login}')
    flags = await admin.fetchrow(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = $1", login
    )
    assert (flags["rolsuper"], flags["rolbypassrls"]) == (False, False)
    return password


async def _drop_approver_login(admin, login: str, dbname: str) -> None:
    if not await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", login):
        return
    await admin.execute(f'REVOKE CONNECT ON DATABASE "{dbname}" FROM {login}')
    await admin.execute(f"DROP ROLE {login}")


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


@pytest.mark.parametrize(
    ("node_key", "code"),
    [("n4", "AQUIFER_BUDGET_NODE_SOURCE_UNBOUND"), ("n3", "AQUIFER_BUDGET_NODE_SOURCE_MISMATCH")],
)
async def test_an_aquifer_share_is_charged_only_at_the_fields_own_source_node(live, node_key, code):
    """O7 (v297): a source node with no water source, or with another source of the same
    project, never carries the field's aquifer share; nothing is written.

    Before v297 both reserved: the resolver checked only ``node_type = 'source'``.
    """
    app = live["app"]
    await _insert_budget(app, live)
    with pytest.raises(ValueError, match=f"^{code}$"):
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key=node_key,
                field_key="f1",
                start=PERIOD_START + HOUR,
                flow="10",
                ref=f"o7-{node_key}",
            )
    await _scope(app, live["tenant"])
    assert await app.fetchval("SELECT count(*) FROM irrigation_resource_reservations") == 0


async def test_the_database_binds_a_node_only_to_a_source_of_its_tenant(live):
    """v297 refuses a binding on a non-source node and a binding to another tenant's source."""
    admin, project = live["admin"], live["project"]
    insert = (
        "INSERT INTO irrigation_hydraulic_nodes (id, tenant_id, project_id, node_type, "
        "elevation_m, water_source_id) VALUES ($1,$2,$3,$4,0,$5)"
    )
    for args, sqlstate in (
        ((uuid4(), live["tenant"], project, "valve", live["source"]), "23514"),
        ((uuid4(), live["tenant"], project, "source", uuid4()), "23503"),
    ):
        with pytest.raises(asyncpg.PostgresError) as exc:
            await admin.execute(insert, *args)
        assert exc.value.sqlstate == sqlstate, exc.value
    # A bound source cannot be deleted from under its node (only the node references it here).
    lone = uuid4()
    await admin.execute(
        "INSERT INTO irrigation_water_sources (id, tenant_id, project_id, source_type, name) "
        "VALUES ($1,$2,$3,'well','o7-lone')",
        lone,
        live["tenant"],
        project,
    )
    await admin.execute(insert, uuid4(), live["tenant"], project, "source", lone)
    with pytest.raises(asyncpg.PostgresError) as exc:
        await admin.execute(
            "DELETE FROM irrigation_water_sources WHERE id = $1 AND tenant_id = $2",
            lone,
            live["tenant"],
        )
    assert exc.value.sqlstate == "23503", exc.value
    assert exc.value.constraint_name == "fk_hydraulic_node_water_source", exc.value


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


async def test_expiry_holds_a_budgeted_dispatched_reservation_for_reconciliation(live):
    """A budgeted reservation is written with its dispatch request and no production path
    records activation, so after its window the water may have been drawn. Expiring it handed
    the share out again (20 m3 + 20 m3 admitted against 30 m3). It is now held: the remaining
    share does not move and the row is listed for reconciliation. An unbudgeted reservation
    (flow capacity only) still expires."""
    _, adapter, kernel, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    await _insert_budget(app, live, share="30")
    start = PERIOD_START + HOUR
    async with app.transaction():
        held = await _reserve(
            app, live, node_key="n1", field_key="f1", start=start, flow="20", ref="expiry-held"
        )
    async with app.transaction():
        await _scope(app, tenant)
        free = await adapter.reserve_and_request_dispatch_db(
            app,
            tenant_id=tenant,
            project_id=live["project"],
            requested_start=start,
            requested_end=start + HOUR,
            resources=[
                adapter.ResourceRequest(
                    live["nv"], kernel.ResourcePolicy.SHARED_CAPACITY, Decimal("5"), Decimal("100")
                )
            ],
            execution_ref_type="manual_execution",
            execution_ref_id="expiry-unbudgeted",
            idempotency_key="expiry-unbudgeted",
            calculation_model_version="aquifer-cert",
            execution_port=_Port(),
            correlation_id=tenant,
        )
    before = await _view(live)
    assert before.remaining_m3 == Decimal("10")

    after_window = start + HOUR + timedelta(minutes=1)
    async with app.transaction(isolation="read_committed"):
        await _scope(app, tenant)
        expired = await lifecycle.expire_due(app, tenant_id=tenant, now=after_window)
    assert expired == 1
    await _scope(app, tenant)
    states = {
        str(r["reservation_id"]): r["state"]
        for r in await app.fetch(
            "SELECT reservation_id, state FROM irrigation_resource_reservations "
            "WHERE reservation_id = ANY($1::uuid[])",
            [UUID(held.reservation_ids[0]), UUID(free.reservation_ids[0])],
        )
    }
    assert states == {held.reservation_ids[0]: "reserved", free.reservation_ids[0]: "expired"}
    assert (await _view(live)).remaining_m3 == before.remaining_m3
    async with app.transaction():
        await _scope(app, tenant)
        listed = await lifecycle.held_for_reconciliation(app, tenant_id=tenant, now=after_window)
    assert [str(r) for r in listed] == [held.reservation_ids[0]]

    # The share is still charged: a second 20 m3 on the other well is refused.
    with pytest.raises(adapter.CapacityNotAdmissible) as refused:
        async with app.transaction():
            await _reserve(
                app,
                live,
                node_key="n2",
                field_key="f2",
                start=PERIOD_START + 10 * HOUR,
                flow="20",
                ref="expiry-second",
            )
    assert refused.value.admission.blocking_code == "PERIOD_VOLUME_EXCEEDED"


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
    of both MPC paths. Daily MPC reaches the missing location. Hourly MPC reads its active
    season and reaches the missing owner graph before paying for weather. A well field with
    only a declared synthetic budget, or a window that runs past the last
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
            "INSERT INTO fields (field_id, name, tenant_id, area_ha) VALUES ($1, $1, $2::uuid, 1)",
            live[key],
            str(tenant),
        )
    await admin.execute(
        "INSERT INTO seasons (season_id, tenant_id, field_id, status) "
        "VALUES ($1, $2::uuid, $3, 'active')",
        f"aq-s1-{tenant}",
        str(tenant),
        live["f1"],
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
                passed = await post("f1", endpoint, payload)
                if endpoint == "recommendation":
                    assert passed.status_code == 422, (endpoint, passed.text)
                    assert "lat/lon" in passed.json()["detail"]
                else:
                    assert passed.status_code == 200, (endpoint, passed.text)
                    assert (
                        passed.json()["reason"] == "canonical_irrigation_capability_graph_missing"
                    )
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


# --- governed entry point (IRR-AQUIFER-BUDGET-RESERVATION-NOT-WIRED-01) ------------------------
# ``reserve_authoritative_intent`` resolves target → persisted path → verified capability itself,
# so these tests seed that chain as admin and reserve only by intent, as a production caller does.

GOVERNED_AQUIFER = "cert-fixture:aquifer-governed"
GOVERNED_AUTHORITY = "cert-fixture:no-real-authority"


async def _seed_governed_path(
    ctx, *targets: tuple[str, str], origin="n1", terminal="nv", hydraulic_version=HYDRAULIC_VERSION
):
    """Segment origin → terminal, a verified capability and one binding per (type, id)."""
    admin, tenant, project = ctx["admin"], ctx["tenant"], ctx["project"]
    await admin.execute(
        "INSERT INTO irrigation_hydraulic_segments (tenant_id, project_id, from_node_id, "
        "to_node_id, length_m, internal_diameter_mm, material, absolute_roughness_mm, "
        "pressure_rating_bar) VALUES ($1,$2,$3,$4,100,100,'pvc',0.0015,10)",
        tenant,
        project,
        ctx[origin],
        ctx[terminal],
    )
    if not await admin.fetchval(
        "SELECT EXISTS (SELECT 1 FROM canonical_hydraulic_capabilities WHERE tenant_id=$1)",
        tenant,
    ):
        well = await admin.fetchval(
            "SELECT id FROM irrigation_wells WHERE tenant_id=$1 ORDER BY name LIMIT 1", tenant
        )
        pump = await admin.fetchval(
            "INSERT INTO irrigation_pumps (tenant_id, project_id, water_source_id, well_id, "
            "name, pump_type) VALUES ($1,$2,$3,$4,'cert-pump','submersible') RETURNING id",
            tenant,
            project,
            ctx["source"],
            well,
        )
        await admin.execute(
            "INSERT INTO canonical_hydraulic_capabilities (capability_id, tenant_id, project_id, "
            "well_id, pump_id, target_asset_id, status, operational_eligible, "
            "maximum_deliverable_flow_lps, capability_digest, payload) "
            "VALUES ($1,$2,$3,$4,$5,'cert-target','verified',true,1000,$6,"
            "jsonb_strip_nulls(jsonb_build_object('product_version',$7::text)))",
            f"cert-cap-{uuid4()}",
            tenant,
            project,
            well,
            pump,
            "a" * 64,
            hydraulic_version,
        )
    for target_type, target_id in targets:
        await admin.execute(
            "INSERT INTO irrigation_target_bindings (tenant_id, project_id, terminal_node_id, "
            "target_type, target_id, target_version_id, valid_from) "
            "VALUES ($1,$2,$3,$4,$5,'tv1',$6)",
            tenant,
            project,
            ctx[terminal],
            target_type,
            target_id,
            VALID_FROM - timedelta(days=1),
        )


async def _reserve_governed(
    ctx,
    *,
    target_id: str,
    start: datetime,
    flow: str,
    ref: str,
    digest: str | None = None,
    target_type: str = "field",
):
    """Reserve by intent on the tenant-scoped connection; the digest only when one is planned."""
    from api.irrigation_authoritative_reservation import reserve_authoritative_intent

    app = ctx["app"]
    extra = {} if digest is None else {"aquifer_budget_digest": digest}
    await _scope(app, ctx["tenant"])
    async with app.transaction():
        return await reserve_authoritative_intent(
            app,
            tenant_id=ctx["tenant"],
            project_id=ctx["project"],
            target_type=target_type,
            target_id=target_id,
            target_version_id="tv1",
            requested_start=start,
            requested_end=start + HOUR,
            requested_flow_m3h=Decimal(flow),
            execution_ref_type="manual_execution",
            execution_ref_id=ref,
            calculation_model_version="aquifer-cert",
            execution_port=_Port(),
            correlation_id=ctx["tenant"],
            **extra,
        )


async def _approved_budget(ctx, share: str = "2500") -> None:
    await _insert_budget(
        ctx["app"],
        ctx,
        share=share,
        kind="approved",
        aquifer=GOVERNED_AQUIFER,
        authority=GOVERNED_AUTHORITY,
    )


async def _written(ctx) -> tuple[int, int]:
    app = ctx["app"]
    await _scope(app, ctx["tenant"])
    return (
        await app.fetchval("SELECT count(*) FROM hydraulic_capacity_evaluations"),
        await app.fetchval("SELECT count(*) FROM irrigation_resource_reservations"),
    )


@pytest.mark.parametrize("version", ["hydraulic-capability/1.0.0", None])
async def test_governed_reservation_requires_requalified_hydraulics(live, version):
    await _seed_governed_path(live, ("field", live["f1"]), hydraulic_version=version)
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    digest = (await _view(live, start=start)).budget_digest
    with pytest.raises(
        ValueError, match="^canonical_hydraulic_capability_requalification_required$"
    ):
        await _reserve_governed(
            live,
            target_id=live["f1"],
            start=start,
            flow="10",
            ref="stale-hydraulics",
            digest=digest,
        )
    assert await _written(live) == (0, 0)


async def test_governed_reservation_uses_owner_activation_gate_by_default(live, monkeypatch):
    """Omitting the optional injection must not omit production gate enforcement."""
    from api import irrigation_activation_gate as gate

    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    digest = (await _view(live, start=start)).budget_digest
    calls = []

    async def enforce(**kwargs):
        calls.append("called")
        if len(calls) == 1:
            raise gate.IrrigationActivationNotEnabled("test", "revoked")
        return {"enforced": True, "gate_state": "enabled"}

    monkeypatch.setenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", "1")
    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    with pytest.raises(gate.IrrigationActivationNotEnabled):
        await _reserve_governed(
            live, target_id=live["f1"], start=start, flow="10", ref="gate-deny", digest=digest
        )
    assert calls == ["called"]
    assert await _written(live) == (0, 0)
    outcome = await _reserve_governed(
        live, target_id=live["f1"], start=start, flow="10", ref="gate-admit", digest=digest
    )
    assert len(outcome.reservation_ids) == 2
    assert calls == ["called", "called"]
    assert await _written(live) == (1, 2)


async def test_governed_reservation_charges_the_approved_share_of_a_well_field(live):
    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    planned = await _view(live, start=start)
    outcome = await _reserve_governed(
        live,
        target_id=live["f1"],
        start=start,
        flow="1000",
        ref="governed-a",
        digest=planned.budget_digest,
    )
    assert len(outcome.reservation_ids) == 2  # origin source + terminal valve
    app = live["app"]
    evaluation = await app.fetchrow(
        "SELECT maximum_safe_flow_m3h, derating_factors -> 'period_volume_budgets' AS period_budgets "
        "FROM hydraulic_capacity_evaluations "
        "WHERE evaluation_id = $1::uuid",
        outcome.evaluation_id,
    )
    import json

    assert evaluation["maximum_safe_flow_m3h"] == Decimal("3600")
    budgets = json.loads(evaluation["period_budgets"])
    # Exactly the origin source node carries the aquifer charge, from the approved row.
    assert list(budgets) == [str(live["n1"])]
    assert budgets[str(live["n1"])]["shared_resource_id"] == GOVERNED_AQUIFER
    assert budgets[str(live["n1"])]["evidence_ref"].endswith(planned.budget_digest)
    after = await _view(live, start=start)
    assert (after.unsettled_reserved_m3, after.remaining_m3) == (Decimal("1000"), Decimal("1500"))


@pytest.mark.parametrize("change", ["node_binding", "source_type"])
async def test_governed_budgeted_reservation_locks_origin_until_commit(live, monkeypatch, change):
    """Owner edits cannot invalidate a charged origin while dispatch is being recorded."""
    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    digest = (await _view(live, start=start)).budget_digest
    attempts = []

    async def edit_origin():
        if change == "node_binding":
            return await live["admin"].execute(
                "UPDATE irrigation_hydraulic_nodes SET water_source_id=$1 "
                "WHERE tenant_id=$2 AND id=$3",
                live["other_source"],
                live["tenant"],
                live["n1"],
            )
        # A non-key update of the classification must conflict with FOR SHARE,
        # even when its value is unchanged (FK KEY SHARE alone is insufficient).
        return await live["admin"].execute(
            "UPDATE irrigation_water_sources SET source_type=source_type "
            "WHERE tenant_id=$1 AND id=$2",
            live["tenant"],
            live["source"],
        )

    async def request_dispatch(self, conn, **kwargs):
        with pytest.raises(asyncpg.LockNotAvailableError):
            async with live["admin"].transaction():
                await live["admin"].execute("SET LOCAL lock_timeout = '250ms'")
                await edit_origin()
        attempts.append(change)
        return "aquifer-cert"

    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    outcome = await _reserve_governed(
        live,
        target_id=live["f1"],
        start=start,
        flow="10",
        ref="locked-budgeted-origin",
        digest=digest,
    )
    assert len(outcome.reservation_ids) == 2
    assert attempts == [change]
    assert (await _view(live, start=start)).unsettled_reserved_m3 == Decimal("10")
    assert await edit_origin() == "UPDATE 1"


@pytest.mark.parametrize("retyped", ["canal", "reservoir", "river", "other"])
async def test_budgeted_reservation_rechecks_source_type_after_field_read(
    live, monkeypatch, retyped
):
    from api import irrigation_source_binding as budget

    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    digest = (await _view(live, start=start)).budget_digest
    original = budget._field_well_source
    dispatches = []
    # v353 refuses this change now. The re-check stays for a database that has not got it yet,
    # which is what this setting makes of the owner's session: its triggers do not run.
    await live["admin"].execute("SET session_replication_role = replica")

    async def retype_after_read(conn, tenant_id, field_id, starts_at, ends_at):
        source = await original(conn, tenant_id, field_id, starts_at, ends_at)
        assert source == live["source"]
        assert (
            await live["admin"].execute(
                "UPDATE irrigation_water_sources SET source_type=$3 WHERE tenant_id=$1 AND id=$2",
                live["tenant"],
                live["source"],
                retyped,
            )
            == "UPDATE 1"
        )
        return source

    async def request_dispatch(self, conn, **kwargs):
        dispatches.append(kwargs["evaluation_id"])
        return "aquifer-cert"

    monkeypatch.setattr(budget, "_field_well_source", retype_after_read)
    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_NODE_SOURCE_MISMATCH$"):
        await _reserve_governed(
            live,
            target_id=live["f1"],
            start=start,
            flow="10",
            ref="retyped-budgeted-origin",
            digest=digest,
        )
    assert await _written(live) == (0, 0)
    assert dispatches == []


async def test_governed_reservation_of_a_well_field_requires_the_planned_digest(live):
    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    for digest in (None, "  "):
        with pytest.raises(ValueError, match="^AQUIFER_BUDGET_DIGEST_REQUIRED$"):
            await _reserve_governed(
                live,
                target_id=live["f1"],
                start=PERIOD_START + HOUR,
                flow="10",
                ref="governed-no-digest",
                digest=digest,
            )
    assert await _written(live) == (0, 0)


async def test_governed_reservation_refuses_beyond_the_remaining_share(live):
    _, adapter, _, _ = _modules()
    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    digest = (await _view(live)).budget_digest
    await _reserve_governed(
        live,
        target_id=live["f1"],
        start=PERIOD_START + HOUR,
        flow="1500",
        ref="governed-first",
        digest=digest,
    )
    # A later window of the same period: the first governed reservation already holds 1500.
    with pytest.raises(adapter.CapacityNotAdmissible) as refused:
        await _reserve_governed(
            live,
            target_id=live["f1"],
            start=PERIOD_START + 3 * HOUR,
            flow="1500",
            ref="governed-over",
            digest=digest,
        )
    assert refused.value.admission.blocking_code == "PERIOD_VOLUME_EXCEEDED"
    assert refused.value.resource_node_id == str(live["n1"])
    assert await _written(live) == (1, 2)


async def test_governed_reservation_refuses_a_synthetic_only_budget(live):
    await _seed_governed_path(live, ("field", live["f1"]))
    await _insert_budget(live["app"], live)  # declared_synthetic
    view = await _view(live)
    assert view.operational_authority is False
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_SYNTHETIC_NOT_OPERATIONAL$"):
        await _reserve_governed(
            live,
            target_id=live["f1"],
            start=PERIOD_START + HOUR,
            flow="10",
            ref="governed-synthetic",
            digest=view.budget_digest,
        )
    assert await _written(live) == (0, 0)


async def test_governed_reservation_refuses_well_origin_without_field_binding(live):
    """The persisted well origin is not made unbudgeted by a missing field binding."""
    no_well = f"aq-nowell-{uuid4()}"
    await _seed_governed_path(live, ("field", no_well))
    await _approved_budget(live)
    with pytest.raises(ValueError, match="^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"):
        await _reserve_governed(
            live, target_id=no_well, start=PERIOD_START + HOUR, flow="10", ref="unbound-well"
        )
    assert await _written(live) == (0, 0)


async def _seed_governed_canal(live):
    no_well = f"aq-nowell-{uuid4()}"
    surface_source = uuid4()
    await live["admin"].execute(
        "INSERT INTO irrigation_water_sources (id, tenant_id, project_id, source_type, name) "
        "VALUES ($1,$2,$3,'canal','cert-canal')",
        surface_source,
        live["tenant"],
        live["project"],
    )
    await live["admin"].execute(
        "UPDATE irrigation_hydraulic_nodes SET water_source_id=$1 WHERE tenant_id=$2 AND id=$3",
        surface_source,
        live["tenant"],
        live["n4"],
    )
    await _seed_governed_path(live, ("field", no_well), origin="n4")
    return no_well, surface_source


async def test_governed_reservation_of_a_field_without_a_well_is_unchanged(live):
    """Control: actual non-well origin, no digest and no aquifer charge."""
    no_well, _ = await _seed_governed_canal(live)
    await _approved_budget(live)
    outcome = await _reserve_governed(
        live, target_id=no_well, start=PERIOD_START + HOUR, flow="1000", ref="governed-no-well"
    )
    assert len(outcome.reservation_ids) == 2
    app = live["app"]
    factors = await app.fetchval(
        "SELECT derating_factors::text FROM hydraulic_capacity_evaluations "
        "WHERE evaluation_id = $1::uuid",
        outcome.evaluation_id,
    )
    assert factors == "{}"
    assert (await _view(live)).unsettled_reserved_m3 == Decimal("0")


async def _change_canal_origin(live, surface_source, change):
    if change == "node_binding":
        await live["admin"].execute(
            "UPDATE irrigation_hydraulic_nodes SET water_source_id=$1 WHERE tenant_id=$2 AND id=$3",
            live["source"],
            live["tenant"],
            live["n4"],
        )
    else:
        await live["admin"].execute(
            "UPDATE irrigation_water_sources SET source_type='well' WHERE tenant_id=$1 AND id=$2",
            live["tenant"],
            surface_source,
        )


@pytest.mark.parametrize("change", ["node_binding", "source_type"])
async def test_governed_reservation_rechecks_origin_after_activation(live, monkeypatch, change):
    from api import irrigation_activation_gate as gate

    target, surface_source = await _seed_governed_canal(live)
    dispatches = []

    async def enforce(**kwargs):
        await _change_canal_origin(live, surface_source, change)
        return {"enforced": True, "gate_state": "enabled"}

    async def request_dispatch(self, conn, **kwargs):
        dispatches.append(kwargs["evaluation_id"])
        return "aquifer-cert"

    monkeypatch.setenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", "1")
    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    with pytest.raises(ValueError, match="^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"):
        await _reserve_governed(
            live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="rebound-canal"
        )
    assert await _written(live) == (0, 0)
    assert dispatches == []


async def test_governed_reservation_rechecks_field_binding_after_activation(live, monkeypatch):
    from api import irrigation_activation_gate as gate

    target, _ = await _seed_governed_canal(live)
    dispatches = []

    async def enforce(**kwargs):
        await live["admin"].execute(
            "INSERT INTO field_irrigation_source_assignments "
            "(tenant_id, field_id, water_source_id, valid_from) VALUES ($1,$2,$3,$4)",
            live["tenant"],
            target,
            live["source"],
            VALID_FROM,
            timeout=10,  # asked under the field's lock, this would wait for ever
        )
        return {"enforced": True, "gate_state": "enabled"}

    async def request_dispatch(self, conn, **kwargs):
        dispatches.append(kwargs["evaluation_id"])
        return "aquifer-cert"

    monkeypatch.setenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", "1")
    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    with pytest.raises(ValueError, match="^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"):
        await _reserve_governed(
            live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="rebound-field"
        )
    assert await _written(live) == (0, 0)
    assert dispatches == []


async def _assign_well_while_activating(live, monkeypatch, target, valid_from):
    """Bind the field to the well after its first resolution, and count the dispatches."""
    from api import irrigation_activation_gate as gate

    dispatches = []

    async def enforce(**kwargs):
        await live["admin"].execute(
            "INSERT INTO field_irrigation_source_assignments "
            "(tenant_id, field_id, water_source_id, valid_from) VALUES ($1,$2,$3,$4)",
            live["tenant"],
            target,
            live["source"],
            valid_from,
            timeout=10,  # asked under the field's lock, this would wait for ever
        )
        return {"enforced": True, "gate_state": "enabled"}

    async def request_dispatch(self, conn, **kwargs):
        dispatches.append(kwargs["evaluation_id"])
        return "aquifer-cert"

    monkeypatch.setenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", "1")
    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    return dispatches


async def test_an_origin_without_a_source_is_still_rechecked_for_the_field(live, monkeypatch):
    """A node that names no source must not end the re-check before the field's binding."""
    target, _ = await _seed_governed_canal(live)
    await live["admin"].execute(
        "UPDATE irrigation_hydraulic_nodes SET water_source_id=NULL WHERE tenant_id=$1 AND id=$2",
        live["tenant"],
        live["n4"],
    )
    dispatches = await _assign_well_while_activating(live, monkeypatch, target, VALID_FROM)
    with pytest.raises(ValueError, match="^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"):
        await _reserve_governed(
            live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="unbound-origin"
        )
    assert await _written(live) == (0, 0)
    assert dispatches == []


@pytest.mark.parametrize(
    ("offset", "refused"),
    [
        (HOUR - timedelta(minutes=1), True),  # begins in the window's last minute
        (HOUR, False),  # begins when the window ends
    ],
)
async def test_the_recheck_reads_the_reservations_own_window(live, monkeypatch, offset, refused):
    target, _ = await _seed_governed_canal(live)
    start = PERIOD_START + HOUR
    dispatches = await _assign_well_while_activating(live, monkeypatch, target, start + offset)

    def reserve():
        return _reserve_governed(live, target_id=target, start=start, flow="10", ref="window-edge")

    if refused:
        with pytest.raises(ValueError, match="^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"):
            await reserve()
        assert await _written(live) == (0, 0)
    else:
        assert len((await reserve()).reservation_ids) == 2
    assert len(dispatches) == (0 if refused else 1)


async def test_an_unreadable_binding_in_the_recheck_refuses(live, monkeypatch):
    """The first read succeeds; the locked one answers what the reader says of a failed query."""
    from api import irrigation_authoritative_reservation as reservation

    target, _ = await _seed_governed_canal(live)
    original = reservation.aquifer_allocation_blocker
    answers = []

    async def second_read_fails(conn, field_id, **kwargs):
        answer = await original(conn, field_id, **kwargs)
        answers.append("water_source_binding_unresolved" if answers else answer)
        return answers[-1]

    monkeypatch.setattr(reservation, "aquifer_allocation_blocker", second_read_fails)
    with pytest.raises(ValueError, match="^WATER_SOURCE_BINDING_UNRESOLVED$"):
        await _reserve_governed(
            live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="unreadable"
        )
    assert answers == [None, "water_source_binding_unresolved"]
    assert await _written(live) == (0, 0)


async def test_the_source_read_names_its_tenant_without_relying_on_rls(live):
    """The administrator bypasses RLS, so only the statement's own condition is left."""
    from api.irrigation_source_binding import BUDGETED_SOURCE_SQL

    admin = live["admin"]
    assert await admin.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
    read = [str(live["tenant"]), str(uuid4())]
    found = [await admin.fetchval(BUDGETED_SOURCE_SQL, tenant, live["source"]) for tenant in read]
    assert found == ["well", None]


@pytest.mark.parametrize("change", ["node_binding", "source_type"])
async def test_governed_reservation_locks_canal_origin_until_commit(live, monkeypatch, change):
    target, surface_source = await _seed_governed_canal(live)

    async def request_dispatch(self, conn, **kwargs):
        with pytest.raises(asyncpg.LockNotAvailableError):
            async with live["admin"].transaction():
                await live["admin"].execute("SET LOCAL lock_timeout = '250ms'")
                await _change_canal_origin(live, surface_source, change)
        return "aquifer-cert"

    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    outcome = await _reserve_governed(
        live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="locked-canal"
    )
    assert len(outcome.reservation_ids) == 2
    await _change_canal_origin(live, surface_source, change)


async def test_governed_reservation_resolves_a_management_zone_to_its_field(live):
    zone, orphan = f"zone-{uuid4()}", f"zone-{uuid4()}"
    await live["admin"].execute(
        "INSERT INTO management_zones (zone_id, field_id, tenant_id) VALUES ($1,$2,$3)",
        zone,
        live["f1"],
        live["tenant"],
    )
    await _seed_governed_path(live, ("management_zone", zone), ("management_zone", orphan))
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_DIGEST_REQUIRED$"):
        await _reserve_governed(
            live, target_type="management_zone", target_id=zone, start=start, flow="10", ref="z0"
        )
    # A zone with no management_zones row has no field to check: refused, never guessed.
    with pytest.raises(ValueError, match="^AQUIFER_TARGET_FIELD_UNRESOLVED$"):
        await _reserve_governed(
            live, target_type="management_zone", target_id=orphan, start=start, flow="10", ref="z1"
        )
    assert await _written(live) == (0, 0)
    digest = (await _view(live, start=start)).budget_digest
    await _reserve_governed(
        live,
        target_type="management_zone",
        target_id=zone,
        start=start,
        flow="10",
        ref="z2",
        digest=digest,
    )
    assert (await _view(live, start=start)).unsettled_reserved_m3 == Decimal("10")


async def test_governed_reservation_refuses_an_aquifer_charge_on_a_reservoir_origin(live):
    admin = live["admin"]
    for key, node_type in (("nr", "reservoir"), ("nv2", "valve")):
        live[key] = uuid4()
        await admin.execute(
            "INSERT INTO irrigation_hydraulic_nodes (id, tenant_id, project_id, node_type, "
            "elevation_m) VALUES ($1,$2,$3,$4,0)",
            live[key],
            live["tenant"],
            live["project"],
            node_type,
        )
    await _seed_governed_path(live, ("field", live["f2"]), origin="nr", terminal="nv2")
    await _approved_budget(live)
    with pytest.raises(ValueError, match="^AQUIFER_BUDGET_NODE_NOT_SOURCE$"):
        await _reserve_governed(
            live,
            target_id=live["f2"],
            start=PERIOD_START + HOUR,
            flow="10",
            ref="governed-reservoir",
            digest=(await _view(live, field_key="f2")).budget_digest,
        )
    assert await _written(live) == (0, 0)


async def test_only_the_approver_role_writes_an_approved_budget(live):
    """O1 (v296): the restricted app role cannot mint, widen or re-version an approved budget.

    It keeps the two writes that only lower authority: proven use (settlement) and one-way
    revocation. A member of ``sahool_water_budget_approver`` can approve and re-version.
    Before v296 the app-role INSERT below succeeded and the MPC planned on it (lab O1).
    """
    app, approver, tenant = live["app"], live["approver"], live["tenant"]
    assert not await app.fetchval(
        "SELECT pg_has_role(current_user, $1, 'MEMBER')", APPROVER_GROUP
    ), "the runtime app role must never hold the approver membership"
    approved = dict(kind="approved", aquifer=GOVERNED_AQUIFER, authority=GOVERNED_AUTHORITY)

    # The app role cannot mint an approved budget (routing disabled by a ctx without "app").
    with pytest.raises(asyncpg.PostgresError) as exc:
        async with app.transaction():
            await _insert_budget(app, {**live, "app": None}, **approved)
    assert exc.value.sqlstate == "42501", exc.value
    await _scope(app, tenant)
    assert (
        await app.fetchval(
            "SELECT count(*) FROM irrigation_water_allocations WHERE budget_kind = 'approved'"
        )
        == 0
    )

    # The approver can.
    row = await _insert_budget(approver, live, **approved)
    update = "UPDATE irrigation_water_allocations SET {} WHERE id = $1"
    await _scope(app, tenant)
    # Settlement stays with the app role: proven use only grows the used volume.
    await app.execute(update.format("daily_used_m3 = 100, updated_at = NOW()"), row)
    # Widening the share, re-pointing the approver or re-versioning needs the approver.
    for change in (
        "daily_allocation_m3 = 9999, budget_version = 'v2'",
        "budget_approved_by = 'self-approved', budget_version = 'v2'",
        "budget_valid_to = budget_valid_to + interval '30 days', budget_version = 'v2'",
        "evidence = '{\"approved\": true}'::jsonb",
    ):
        await _refused(app, update.format(change), row, sqlstate="42501")
    await _scope(approver, tenant)
    await approver.execute(update.format("daily_allocation_m3 = 3000, budget_version = 'v2'"), row)
    # Revocation lowers authority, so the app role may revoke. Reinstating raises it: v293
    # accepts a reinstatement that carries a new budget_version (the change below does), so
    # v296 is the only guard that refuses it for the app role.
    await app.execute(
        update.format("budget_revoked_at = NOW(), budget_revocation_reason = 'cert revoke'"),
        row,
    )
    with pytest.raises(asyncpg.PostgresError) as exc:
        async with app.transaction():
            await app.execute(
                update.format(
                    "budget_revoked_at = NULL, budget_revocation_reason = NULL, "
                    "budget_version = 'v3'"
                ),
                row,
            )
    assert exc.value.sqlstate == "42501", exc.value
    final = await app.fetchrow(
        "SELECT daily_allocation_m3, daily_used_m3, budget_version, budget_approved_by, "
        "budget_revoked_at IS NOT NULL AS revoked FROM irrigation_water_allocations WHERE id = $1",
        row,
    )
    assert final["daily_allocation_m3"] == Decimal("3000")
    assert final["daily_used_m3"] == Decimal("100")
    assert final["budget_version"] == "v2"
    assert final["budget_approved_by"] == "aquifer-cert-fixture"
    assert final["revoked"] is True


async def _active_budgeted_reservation(
    live, ref: str, *, start: datetime = PERIOD_START + HOUR
) -> UUID:
    _, _, _, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    quota_start = start - HOUR
    await _insert_budget(
        app,
        live,
        period=(quota_start, quota_start + timedelta(days=1)),
        valid_from=min(VALID_FROM, quota_start),
    )
    async with app.transaction():
        outcome = await _reserve(
            app, live, node_key="n1", field_key="f1", start=start, flow="100", ref=ref
        )
    reservation = UUID(outcome.reservation_ids[0])
    async with app.transaction():
        await _scope(app, tenant)
        await lifecycle.transition(
            app, tenant_id=tenant, reservation_id=reservation, target_state="active"
        )
    return reservation


async def test_elapsed_active_aquifer_reservation_requires_reconciliation(live):
    """An activated but unsettled aquifer reservation must not disappear from recovery."""
    budget, _, _, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    reservation = await _active_budgeted_reservation(live, "active-reconciliation")
    after_window = PERIOD_START + 2 * HOUR + timedelta(minutes=1)
    await _scope(app, tenant)
    assert await lifecycle.held_for_reconciliation(app, tenant_id=tenant, now=PERIOD_START) == []
    async with app.transaction(isolation="read_committed"):
        await _scope(app, tenant)
        assert await lifecycle.expire_due(app, tenant_id=tenant, now=after_window) == 0
    assert await lifecycle.held_for_reconciliation(
        app, tenant_id=tenant, now=after_window, limit=1
    ) == [reservation]
    assert (await _view(live)).unsettled_reserved_m3 == Decimal("100")
    async with app.transaction():
        await budget.settle_aquifer_reservation(
            app, tenant_id=str(tenant), reservation_id=reservation, proven_m3=Decimal("0")
        )
    await _scope(app, tenant)
    assert await lifecycle.held_for_reconciliation(app, tenant_id=tenant, now=after_window) == []


async def test_lifecycle_worker_warns_for_tenant_with_only_elapsed_active_aquifer_hold(
    live, caplog
):
    """Run real discovery and reconciliation SQL on an isolated tenant."""
    from api import irrigation_reservation_lifecycle_worker as worker

    app, tenant = live["app"], live["tenant"]
    start = await app.fetchval("SELECT NOW()") - 2 * HOUR
    reservation = await _active_budgeted_reservation(live, "worker-reconciliation", start=start)
    await _scope(app, tenant)
    assert (
        await app.fetchval(
            "SELECT count(*) FROM irrigation_resource_reservations "
            "WHERE tenant_id=$1 AND state='reserved'",
            tenant,
        )
        == 0
    )

    # Limit the sweep to this test tenant while still exercising the production worker
    # with a real pool. Other integration tests may share the same database.
    async def scope_worker(conn):
        await _scope(conn, tenant)

    with caplog.at_level("WARNING", logger=worker.logger.name):
        async with asyncpg.create_pool(
            APP_DSN, min_size=1, max_size=1, statement_cache_size=0, setup=scope_worker
        ) as pool:
            assert await worker.expire_all_tenants(pool) == 0

    assert (
        worker.logger.name,
        logging.WARNING,
        "AQUIFER_RECONCILIATION_REQUIRED affected_tenants=1",
    ) in caplog.record_tuples
    assert (
        await app.fetchval(
            "SELECT state FROM irrigation_resource_reservations "
            "WHERE tenant_id=$1 AND reservation_id=$2",
            tenant,
            reservation,
        )
        == "active"
    )
    assert (await _view(live, start=start)).unsettled_reserved_m3 == Decimal("100")


async def test_an_aquifer_charged_reservation_leaves_active_only_through_settlement(live):
    """O8 (v298): release or cancel without settlement is refused; the share stays counted.

    Before v298 the v205 transition (and the compensation's direct UPDATE) freed the share
    with no proven use recorded. Settlement, zero use included, is the only exit.
    """
    budget, _, _, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    reservation = await _active_budgeted_reservation(live, "o8-exit")

    for target in ("released", "cancelled"):
        with pytest.raises(asyncpg.PostgresError) as exc:
            async with app.transaction():
                await _scope(app, tenant)
                await lifecycle.transition(
                    app, tenant_id=tenant, reservation_id=reservation, target_state=target
                )
        assert exc.value.sqlstate == "55000", exc.value
    await _scope(app, tenant)
    # Direct SQL never goes through the v205 function: every other way out of active is refused
    # (hospital review of #1724: expired, back to reserved, DELETE), and so is any change to what
    # is counted against the aquifer.
    for sql in (
        "UPDATE irrigation_resource_reservations SET state = 'cancelled', released_at = NOW() "
        "WHERE reservation_id = $1",
        "UPDATE irrigation_resource_reservations SET state = 'expired', released_at = NOW() "
        "WHERE reservation_id = $1",
        "UPDATE irrigation_resource_reservations SET state = 'reserved' WHERE reservation_id = $1",
        "DELETE FROM irrigation_resource_reservations WHERE reservation_id = $1",
        "UPDATE irrigation_resource_reservations SET reserved_flow_m3h = 1 WHERE reservation_id = $1",
        # Re-pointing the node or evaluation would drop the aquifer charge (Copilot, #1724).
        "UPDATE irrigation_resource_reservations SET resource_node_id = gen_random_uuid() "
        "WHERE reservation_id = $1",
        "UPDATE irrigation_resource_reservations SET evaluation_id = gen_random_uuid() "
        "WHERE reservation_id = $1",
    ):
        await _refused(app, sql, reservation, sqlstate="55000")
    # All-or-none: a settlement without its volume is refused by the CHECK (Copilot, #1724).
    budget_for_shape = await app.fetchval(
        "SELECT id FROM irrigation_water_allocations WHERE shared_resource_ref = $1", AQUIFER
    )
    await _refused(
        app,
        "UPDATE irrigation_resource_reservations SET aquifer_settled_budget_id = $2, "
        "aquifer_settled_xact = pg_current_xact_id(), aquifer_settled_at = NOW() "
        "WHERE reservation_id = $1",
        reservation,
        budget_for_shape,
        sqlstate="23514",
    )
    # A settlement must name the budget of the charged aquifer, not any budget of the tenant.
    other_budget = await _insert_budget(
        app, live, source=live["other_source"], aquifer="synthetic:unrelated-aquifer"
    )
    await _scope(app, tenant)
    await _refused(
        app,
        "UPDATE irrigation_resource_reservations SET aquifer_settled_budget_id = $2, "
        "aquifer_settled_proven_m3 = 0, aquifer_settled_xact = pg_current_xact_id(), "
        "aquifer_settled_at = NOW() WHERE reservation_id = $1",
        reservation,
        other_budget,
        sqlstate="55000",
    )
    assert (await _view(live)).unsettled_reserved_m3 == Decimal("100")

    # Settlement, zero use included, is the only exit.
    async with app.transaction():
        settled = await budget.settle_aquifer_reservation(
            app, tenant_id=str(tenant), reservation_id=reservation, proven_m3=Decimal("0")
        )
    assert settled.proven_m3 == Decimal("0")
    await _scope(app, tenant)
    row = await app.fetchrow(
        "SELECT state, aquifer_settled_proven_m3, aquifer_settled_budget_id, aquifer_settled_at "
        "FROM irrigation_resource_reservations WHERE reservation_id = $1",
        reservation,
    )
    assert row["state"] == "released"
    assert row["aquifer_settled_proven_m3"] == Decimal("0")
    assert row["aquifer_settled_budget_id"] is not None and row["aquifer_settled_at"] is not None
    # A settled reservation is never deleted, and its settlement is frozen once it left active.
    await _refused(
        app,
        "DELETE FROM irrigation_resource_reservations WHERE reservation_id = $1",
        reservation,
        sqlstate="55000",
    )
    for change in (
        "aquifer_settled_proven_m3 = 5",
        "aquifer_settled_budget_id = NULL, aquifer_settled_proven_m3 = NULL, "
        "aquifer_settled_xact = NULL, aquifer_settled_at = NULL",
    ):
        await _refused(
            app,
            f"UPDATE irrigation_resource_reservations SET {change} WHERE reservation_id = $1",
            reservation,
            sqlstate="55000",
        )


async def test_dispatch_compensation_keeps_an_aquifer_charged_active_member_counted(live):
    """O8 (v298): a failed-dispatch compensation never cancels an active aquifer-charged member;
    it is refused before any write and the share stays reserved until settlement."""
    _, adapter, _, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    reservation = await _active_budgeted_reservation(live, "o8-compensate")
    with pytest.raises(ValueError, match="^COMPENSATION_AQUIFER_SETTLEMENT_REQUIRED$"):
        async with app.transaction():
            await _scope(app, tenant)
            await adapter.compensate_dispatch_failure(
                app,
                tenant_id=tenant,
                reservation_ids=[str(reservation)],
                execution_request_ref="o8-compensate",
                execution_port=_Port(),
                reason="o8-dispatch-failed",
            )
    await _scope(app, tenant)
    assert (
        await app.fetchval(
            "SELECT state FROM irrigation_resource_reservations WHERE reservation_id = $1",
            reservation,
        )
        == "active"
    )
    assert (await _view(live)).unsettled_reserved_m3 == Decimal("100")

    # Writing a settlement books its proven use into the charged budget in the same statement
    # (lab, #1724): a settlement can never claim use that the budget did not record.
    await _scope(app, tenant)
    budget_id = await app.fetchval(
        "SELECT id FROM irrigation_water_allocations WHERE shared_resource_ref = $1", AQUIFER
    )
    used_before = (await _view(live)).used_m3
    record = (
        "UPDATE irrigation_resource_reservations SET aquifer_settled_budget_id = $2, "
        "aquifer_settled_proven_m3 = {m3}, aquifer_settled_xact = {xact}, aquifer_settled_at = NOW() "
        "WHERE reservation_id = $1"
    )
    # A settlement cannot claim another transaction's id.
    await _scope(app, tenant)
    await _refused(
        app, record.format(m3="40", xact="'1'::xid8"), reservation, budget_id, sqlstate="55000"
    )
    async with app.transaction():
        await _scope(app, tenant)
        await app.execute(
            record.format(m3="40", xact="pg_current_xact_id()"), reservation, budget_id
        )
    assert (await _view(live)).used_m3 == used_before + Decimal("40")
    # Written once: rewriting it (to unbook or double-book) is refused.
    await _scope(app, tenant)
    await _refused(
        app,
        record.format(m3="0", xact="pg_current_xact_id()"),
        reservation,
        budget_id,
        sqlstate="55000",
    )
    # The booked settlement lets the reservation be released, in a later transaction too.
    async with app.transaction():
        await _scope(app, tenant)
        await lifecycle.transition(
            app, tenant_id=tenant, reservation_id=reservation, target_state="released"
        )
    await _scope(app, tenant)
    row = await app.fetchrow(
        "SELECT state, aquifer_settled_proven_m3 FROM irrigation_resource_reservations "
        "WHERE reservation_id = $1",
        reservation,
    )
    assert (row["state"], row["aquifer_settled_proven_m3"]) == ("released", Decimal("40"))
    view = await _view(live)
    assert (view.used_m3, view.unsettled_reserved_m3) == (used_before + Decimal("40"), Decimal("0"))


async def test_reservoir_retyped_to_well_during_activation(live, monkeypatch):
    from api import irrigation_activation_gate as gate

    target = f"aq-retype-{uuid4()}"
    await live["admin"].execute(
        "UPDATE irrigation_hydraulic_nodes SET node_type='reservoir' WHERE id=$1", live["n4"]
    )
    await _seed_governed_path(live, ("field", target), origin="n4")
    dispatches = []

    async def enforce(**kwargs):
        await live["admin"].execute(
            "UPDATE irrigation_hydraulic_nodes SET node_type='source', water_source_id=$1 WHERE id=$2",
            live["source"],
            live["n4"],
        )
        return {"enforced": True, "gate_state": "enabled"}

    async def request_dispatch(self, conn, **kwargs):
        dispatches.append(kwargs["evaluation_id"])
        return "aquifer-cert"

    monkeypatch.setenv("IRR_F01_RESERVATION_ENFORCE_ACTIVATION", "1")
    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    with pytest.raises(ValueError, match="^WATER_SOURCE_BINDING_UNRESOLVED$"):
        await _reserve_governed(
            live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="retyped-reservoir"
        )
    assert await _written(live) == (0, 0)
    assert dispatches == []


async def test_governed_aquifer_intent_outbox_and_settlement_chain(live):
    """One disposable DB transaction: governed intent, real outbox, settlement, peer denial.

    No outbox event is committed or delivered to a worker. The two field targets model two
    consumers of one synthetic share; this is not a field measurement or a dispatch receipt.
    """
    import json

    from api.irrigation_authoritative_reservation import reserve_authoritative_intent
    from api.irrigation_execution_request_port import EmitEventExecutionRequestPort

    # The worker's sibling imports need the API directory on the path, as in its image.
    sys.path.append(str(Path(__file__).resolve().parents[1] / "services/sahool-platform/api"))
    from api.irrigation_dispatch_relay_worker import build_reservation_dispatch_ingest

    budget, adapter, _, lifecycle = _modules()
    app, tenant = live["app"], live["tenant"]
    await _seed_governed_path(live, ("field", live["f1"]), ("field", live["f2"]))
    await _approved_budget(live)
    peer = await _seed_tenant(live["admin"], uuid4())
    await _scope(app, tenant)
    port = EmitEventExecutionRequestPort()

    async def reserve(field_key, start, flow, ref, digest, *, execution_port=port):
        return await reserve_authoritative_intent(
            app,
            tenant_id=tenant,
            project_id=live["project"],
            target_type="field",
            target_id=live[field_key],
            target_version_id="tv1",
            requested_start=start,
            requested_end=start + HOUR,
            requested_flow_m3h=Decimal(flow),
            execution_ref_type="manual_execution",
            execution_ref_id=ref,
            calculation_model_version="aquifer-cert",
            execution_port=execution_port,
            correlation_id=tenant,
            aquifer_budget_digest=digest,
        )

    async def event_count():
        return await app.fetchval(
            "SELECT count(*) FROM events WHERE tenant_id=$1 "
            "AND event_type='irrigation.reservation.dispatch_requested'",
            tenant,
        )

    async def read_intent(outcome, ref):
        event = await app.fetchrow(
            "SELECT event_id, event_type, payload FROM events "
            "WHERE tenant_id=$1 AND entity_id=$2 "
            "AND event_type='irrigation.reservation.dispatch_requested'",
            tenant,
            outcome.evaluation_id,
        )
        assert event is not None
        assert str(event["event_id"]) == outcome.dispatch_intent_id
        assert (
            await app.fetchval(
                "SELECT count(*) FROM event_outbox WHERE event_id=$1", event["event_id"]
            )
            == 1
        )
        mapped = build_reservation_dispatch_ingest(
            source_event_id=str(event["event_id"]),
            event_type=event["event_type"],
            payload=json.loads(event["payload"]),
            correlation_id=str(tenant),
        )
        assert mapped["evaluation_id"] == outcome.evaluation_id
        assert mapped["reservation_ids"] == list(outcome.reservation_ids)
        assert mapped["execution_ref_id"] == ref
        assert mapped["raw_payload"]["state"] == "dispatch_requested"
        return event["event_id"]

    before = await event_count()
    first_start, second_start = PERIOD_START + HOUR, PERIOD_START + 4 * HOUR
    # Roll back even on success. A live outbox worker must never see these test intents.
    tx = app.transaction(isolation="read_committed")
    await tx.start()
    try:
        planned = await _view(live, start=first_start)

        class FailingPort(EmitEventExecutionRequestPort):
            async def request_dispatch(self, conn, **kw):
                await super().request_dispatch(conn, **kw)
                raise RuntimeError("synthetic port failure after emit")

        # Deliberately catch inside the outer transaction. The adapter's own savepoint must
        # discard evaluation, reservations, audit events AND the outbox intent.
        with pytest.raises(RuntimeError, match="synthetic port failure after emit"):
            await reserve(
                "f1",
                first_start,
                "1000",
                "chain-rollback",
                planned.budget_digest,
                execution_port=FailingPort(),
            )
        assert await event_count() == before
        assert await _written(live) == (0, 0)
        assert (await _view(live, start=first_start)).remaining_m3 == Decimal("2500")
        first = await reserve("f1", first_start, "1000", "chain-first", planned.budget_digest)
        first_event = await read_intent(first, "chain-first")
        assert await event_count() == before + 1
        assert await _written(live) == (1, 2)
        held = await _view(live, "f2", start=second_start)
        assert (held.used_m3, held.unsettled_reserved_m3, held.remaining_m3) == (
            Decimal("0"),
            Decimal("1000"),
            Decimal("1500"),
        )
        with pytest.raises(adapter.CapacityNotAdmissible) as refused:
            await reserve("f2", second_start, "1600", "chain-over", held.budget_digest)
        assert refused.value.admission.blocking_code == "PERIOD_VOLUME_EXCEEDED"
        assert await event_count() == before + 1
        assert await _written(live) == (1, 2)

        source_id = await app.fetchval(
            "SELECT reservation_id FROM irrigation_resource_reservations "
            "WHERE tenant_id=$1 AND evaluation_id=$2::uuid AND resource_node_id=$3",
            tenant,
            first.evaluation_id,
            live["n1"],
        )
        assert source_id is not None
        for rid in first.reservation_ids:
            await lifecycle.transition(
                app, tenant_id=tenant, reservation_id=UUID(rid), target_state="active"
            )
        settled = await budget.settle_aquifer_reservation(
            app, tenant_id=str(tenant), reservation_id=source_id, proven_m3=Decimal("900")
        )
        assert settled.used_m3_after == Decimal("900")
        for rid in first.reservation_ids:
            if UUID(rid) != source_id:
                await lifecycle.transition(
                    app, tenant_id=tenant, reservation_id=UUID(rid), target_state="released"
                )
        with pytest.raises(ValueError, match="^AQUIFER_SETTLEMENT_REQUIRES_ACTIVE$"):
            async with app.transaction():
                await budget.settle_aquifer_reservation(
                    app, tenant_id=str(tenant), reservation_id=source_id, proven_m3=Decimal("900")
                )
        remaining = await _view(live, "f2", start=second_start)
        assert (remaining.used_m3, remaining.unsettled_reserved_m3, remaining.remaining_m3) == (
            Decimal("900"),
            Decimal("0"),
            Decimal("1600"),
        )
        second = await reserve("f2", second_start, "1600", "chain-fit", remaining.budget_digest)
        await read_intent(second, "chain-fit")
        assert await event_count() == before + 2
        assert await _written(live) == (2, 4)
        exhausted = await _view(live, "f2", start=second_start)
        assert exhausted.remaining_m3 == Decimal("0")
        await _scope(app, peer["tenant"])
        assert (
            await app.fetchval(
                "SELECT count(*) FROM irrigation_resource_reservations WHERE reservation_id=$1",
                source_id,
            )
            == 0
        )
        assert (
            await budget.remaining_aquifer_allocation(
                app,
                tenant_id=str(peer["tenant"]),
                field_id=live["f1"],
                start=first_start,
                end=first_start + HOUR,
            )
            is None
        )
        # No claim about the outbox's cross-tenant read privileges; the protected budget
        # and reservation rows above are the owner boundary under test.
        await _scope(app, tenant)
        assert (
            await app.fetchval("SELECT count(*) FROM event_outbox WHERE event_id=$1", first_event)
            == 1
        )
    finally:
        await tx.rollback()
    await _scope(app, tenant)
    assert await event_count() == before
    assert await _written(live) == (0, 0)
    assert (await _view(live)).used_m3 == Decimal("0")


@pytest.fixture
async def preopen(live, monkeypatch):
    from secrets import token_urlsafe
    from urllib.parse import urlencode

    import httpx
    from api import decision_service_client, farm_scope, platform_runtime
    from api.routers import internal_service
    from fastapi import FastAPI

    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    async def another_decisions_plan(plan_id, *, tenant_id=None):
        """decision-service's answer for a plan that no ledger proposal made."""
        assert (plan_id, tenant_id) == ("plan-test", str(live["tenant"]))
        return {"decision_id": "dec-test", "dispatch_authorization_id": "dispatch-test"}

    monkeypatch.setattr(decision_service_client, "get_execution_plan_state", another_decisions_plan)
    monkeypatch.setenv(farm_scope.FLAG, "on")
    monkeypatch.setattr(farm_scope, "_present", False)
    key = token_urlsafe(32)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
    monkeypatch.setenv("SAHOOL_ENV", "test")
    monkeypatch.delenv("ACTUATOR_WATER_ASSERTION_ALLOWED_CALLERS", raising=False)
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_REDIS_URL", raising=False)
    tenant, admin, source = live["tenant"], live["admin"], uuid4()
    field = f"aq-preopen-{uuid4().hex}"
    device = f"valve-{uuid4().hex}"
    await admin.execute(
        "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1,$1,$2)", field, tenant
    )
    await admin.execute(
        "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id) "
        "VALUES ($1,$2,$1,'actuator',$3)",
        device,
        tenant,
        field,
    )
    await admin.execute(
        "INSERT INTO irrigation_water_sources "
        "(id, tenant_id, project_id, source_type, name, maximum_allowed_ec_ds_m) "
        "VALUES ($1,$2,$3,'canal','aquifer-cert-canal',2)",
        source,
        tenant,
        live["project"],
    )
    await admin.execute(
        "INSERT INTO field_irrigation_source_assignments "
        "(tenant_id,field_id,water_source_id,valid_from) VALUES ($1,$2,$3,$4)",
        tenant,
        field,
        source,
        VALID_FROM,
    )

    async def add_sample(ec, sampled_at=VALID_FROM):
        await admin.execute(
            "INSERT INTO irrigation_water_quality_samples "
            "(tenant_id,water_source_id,sampled_at,ec_ds_m,quality) "
            "VALUES ($1,$2,$3,$4,'field_validated')",
            tenant,
            source,
            sampled_at,
            ec,
        )

    await add_sample(1)
    app = FastAPI()
    app.include_router(internal_service.router)
    path = f"/internal/fields/{field}/state"
    transport = httpx.ASGITransport(app=app)
    async with (
        asyncpg.create_pool(
            APP_DSN,
            min_size=1,
            max_size=1,
            statement_cache_size=0,
            server_settings={
                "application_name": field,
                "default_transaction_isolation": "repeatable read",
            },
        ) as pool,
        httpx.AsyncClient(transport=transport, base_url="http://platform.test") as client,
    ):
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)

        async def verdict(subject=tenant, *, tamper=None, plan="plan-test"):
            query = urlencode(
                ({"execution_plan_id": plan} if plan else {})
                | {
                    "tenant_id": str(subject),
                    "water_preopen": "1",
                    "device_id": device,
                    "duration_ms": "60000",
                    "execution_request_id": "exec-test",
                    "dispatch_authorization_id": "dispatch-test",
                }
            )
            target = f"{path}?{query}"
            headers = tenant_assertion_headers(
                key=key,
                key_id="current",
                service="actuator-service",
                tenant_id=str(subject),
                method="GET",
                path=target,
            )
            return await client.get(target.replace(*tamper) if tamper else target, headers=headers)

        yield verdict, field, device, source, add_sample


async def test_automatic_preopen_rechecks_live_water_and_holds_an_unreserved_well(live, preopen):
    verdict, field, device, source, add_sample = preopen
    tenant, admin = live["tenant"], live["admin"]
    for tamper in (
        ("duration_ms=60000", "duration_ms=61000"),
        ("dispatch_authorization_id=dispatch-test", "dispatch_authorization_id=dispatch-other"),
    ):
        assert (await verdict(tamper=tamper)).status_code == 403
    allowed = await verdict()
    assert allowed.status_code == 200 and allowed.headers["cache-control"] == "no-store"
    assert allowed.json()["allowed"] is True
    assert allowed.json()["dispatch_authorization_id"] == "dispatch-test"
    # An actuator that does not name the plan it claimed: whose opening it is, nobody can tell.
    nameless = await verdict(plan=None)
    assert (nameless.status_code, nameless.json()) == (503, {"detail": "water_preopen_unavailable"})
    await add_sample(3, datetime.now(UTC) - timedelta(seconds=1))
    changed = await verdict()
    assert changed.json() == {
        "allowed": False,
        "tenant_id": str(tenant),
        "field_id": field,
        "device_id": device,
        "duration_ms": 60_000,
        "execution_request_id": "exec-test",
        "dispatch_authorization_id": "dispatch-test",
        "execution_plan_id": "plan-test",
        "reason": "water_salinity_gate_blocked",
    }
    await admin.execute(
        "UPDATE field_irrigation_source_assignments SET water_source_id=$1 "
        "WHERE tenant_id=$2 AND field_id=$3",
        live["source"],
        tenant,
        field,
    )
    well = await verdict()
    assert well.json()["reason"] == "automatic_well_reservation_required"
    assert (await verdict(uuid4())).status_code == 404


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("source", "water_source_binding_unresolved"),
        ("sample", "water_quality_sample_required"),
        ("limit", "water_quality_evidence_required"),
        ("source_change", "water_source_assignment_changes_in_horizon"),
    ],
)
async def test_automatic_preopen_refuses_incomplete_evidence(live, preopen, missing, reason):
    verdict, field, _, source, _ = preopen
    tenant, admin = live["tenant"], live["admin"]
    if missing == "source":
        await admin.execute(
            "DELETE FROM field_irrigation_source_assignments WHERE tenant_id=$1 AND field_id=$2",
            tenant,
            field,
        )
    elif missing == "sample":
        await admin.execute(
            "DELETE FROM irrigation_water_quality_samples WHERE tenant_id=$1 AND water_source_id=$2",
            tenant,
            source,
        )
    elif missing == "limit":
        await admin.execute(
            "UPDATE irrigation_water_sources SET maximum_allowed_ec_ds_m=NULL "
            "WHERE tenant_id=$1 AND id=$2",
            tenant,
            source,
        )
    else:
        await admin.execute(
            "UPDATE field_irrigation_source_assignments SET valid_to=clock_timestamp() + interval '30 seconds' "
            "WHERE tenant_id=$1 AND field_id=$2",
            tenant,
            field,
        )
    response = await verdict()
    assert response.status_code == 200, response.text
    assert response.json()["allowed"] is False
    assert response.json()["reason"] == reason


async def test_automatic_preopen_database_error_is_retryable(preopen, monkeypatch):
    from api import irrigation_runtime_orchestrator as owner

    verdict, _, _, _, _ = preopen

    async def failed_sample_read(conn, *args, **kwargs):
        await conn.fetchval("SELECT 1 / 0")

    monkeypatch.setattr(owner, "resolve_active_bindings", failed_sample_read)
    response = await verdict()
    assert response.status_code == 503, response.text
    assert response.json() == {"detail": "water_preopen_unavailable"}


async def test_automatic_preopen_timeout_releases_owner_connection(live, preopen, monkeypatch):
    from api import irrigation_runtime_orchestrator as owner
    from api import platform_runtime
    from api.canonical_well_capability import water_quality_lock_key

    verdict, _, _, source, _ = preopen
    admin, tenant = live["admin"], live["tenant"]
    async with admin.transaction():
        await admin.execute(
            "SELECT pg_advisory_xact_lock($1)", water_quality_lock_key(str(tenant), str(source))
        )
        with monkeypatch.context() as patch:
            patch.setattr(owner, "_AUTOMATIC_PREOPEN_TIMEOUT_SECONDS", 0.2)
            response = await asyncio.wait_for(verdict(), timeout=5)
        assert response.status_code == 503, response.text
        assert response.json() == {"detail": "water_preopen_unavailable"}
        assert platform_runtime.get_pool().get_idle_size() == 1
    assert (await verdict()).json()["allowed"] is True


@pytest.mark.parametrize("replace_source", [False, True])
async def test_automatic_preopen_rechecks_evidence_after_source_lock(live, preopen, replace_source):
    from api.canonical_well_capability import water_quality_lock_key

    verdict, field, _, source, add_sample = preopen
    admin, tenant = live["admin"], live["tenant"]
    replacement = uuid4()
    if replace_source:
        await admin.execute(
            "INSERT INTO irrigation_water_sources "
            "(id, tenant_id, project_id, source_type, name, maximum_allowed_ec_ds_m) "
            "VALUES ($1,$2,$3,'canal','aquifer-cert-replacement',2)",
            replacement,
            tenant,
            live["project"],
        )
        await admin.execute(
            "INSERT INTO irrigation_water_quality_samples "
            "(tenant_id,water_source_id,sampled_at,ec_ds_m,quality) "
            "VALUES ($1,$2,$3,1,'field_validated')",
            tenant,
            replacement,
            VALID_FROM,
        )
    pending = None
    try:
        async with admin.transaction():
            await admin.execute(
                "SELECT pg_advisory_xact_lock($1)", water_quality_lock_key(str(tenant), str(source))
            )
            if not replace_source:
                await add_sample(3, datetime.now(UTC) - timedelta(seconds=1))
            pending = asyncio.create_task(verdict())
            async with asyncio.timeout(5):
                while not await admin.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted "
                    "AND pid IN (SELECT pid FROM pg_stat_activity WHERE application_name=$1))",
                    field,
                ):
                    assert not pending.done(), "the verdict must wait for the source writer"
                    await asyncio.sleep(0.01)
            if replace_source:
                await admin.execute(
                    "UPDATE field_irrigation_source_assignments SET water_source_id=$1 "
                    "WHERE tenant_id=$2 AND field_id=$3",
                    replacement,
                    tenant,
                    field,
                )
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 200, response.text
        assert response.json()["allowed"] is False
        expected = (
            "water_source_assignment_changes_in_horizon"
            if replace_source
            else "water_salinity_gate_blocked"
        )
        assert response.json()["reason"] == expected
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


# --- one lock per field for its water sources (v353, ADR-0067,
# AQUIFER-RESERVATION-ASSIGNMENT-RACE-UNSERIALIZED-01) -------------------------------------------
# Two real connections of the restricted role. "It waits" is read from pg_blocking_pids: the test
# names who waits for whom, and nothing here depends on how fast the machine is.
ASSIGN_SQL = (
    "INSERT INTO field_irrigation_source_assignments "
    "(tenant_id, field_id, water_source_id, valid_from) VALUES ($1,$2,$3,$4)"
)
RETYPE_SQL = "UPDATE irrigation_water_sources SET source_type=$3 WHERE tenant_id=$1 AND id=$2"
LOCK_MIGRATION = (
    Path(__file__).resolve().parents[1] / "migrations" / "v353_field_water_source_lock.sql"
)


@pytest.fixture
async def writer(live):
    """Another session of the platform's own role, scoped to the tenant: any writer of sources."""
    conn = await asyncpg.connect(APP_DSN, statement_cache_size=0)
    await _scope(conn, live["tenant"])
    yield conn
    await conn.close()


async def _until_blocked(ctx, task, waiter, holder) -> None:
    async with asyncio.timeout(10):
        while holder.get_server_pid() not in await ctx["admin"].fetchval(
            "SELECT pg_blocking_pids($1)", waiter.get_server_pid()
        ):
            assert not task.done(), f"it did not wait: {task}"
            await asyncio.sleep(0.01)


def _hold_open(monkeypatch):
    """Stop the reservation after its last read and its inserts, before its commit."""
    written, commit = asyncio.Event(), asyncio.Event()

    async def request_dispatch(self, conn, **kwargs):
        written.set()
        await commit.wait()
        return "aquifer-cert"

    monkeypatch.setattr(_Port, "request_dispatch", request_dispatch)
    return written, commit


async def _on_a_canal(live):
    """A field that draws on a canal by assignment, on a path whose origin is another canal."""
    target, origin = await _seed_governed_canal(live)
    assigned = uuid4()
    await live["admin"].execute(
        "INSERT INTO irrigation_water_sources (id, tenant_id, project_id, source_type, name) "
        "VALUES ($1,$2,$3,'canal','cert-assigned-canal')",
        assigned,
        live["tenant"],
        live["project"],
    )
    await live["admin"].execute(ASSIGN_SQL, live["tenant"], target, assigned, VALID_FROM)
    return target, origin, assigned


async def _on_the_well(live):
    await _seed_governed_path(live, ("field", live["f1"]))
    await _approved_budget(live)
    start = PERIOD_START + HOUR
    return live["f1"], start, (await _view(live, start=start)).budget_digest


def _set(change: str) -> str:
    return f"UPDATE field_irrigation_source_assignments SET {change} WHERE tenant_id=$1 AND field_id=$2"


@pytest.mark.parametrize(
    "change",
    [
        "assign_a_well",
        "add_a_second_well",
        "suspend_the_well",
        "remove_the_well",
        "take_the_row",
        "bring_a_row",
    ],
)
async def test_the_fields_sources_do_not_change_under_its_open_reservation(
    live, writer, monkeypatch, change
):
    """A (no budget asked) and C (budget charged). A new assignment waits for the reservation; a
    changed one, which already holds its row, is refused by name and works once that has ended."""
    start, digest, elsewhere = PERIOD_START + HOUR, None, f"aq-elsewhere-{uuid4()}"
    if change == "assign_a_well":
        target, _ = await _seed_governed_canal(live)
    else:
        target, start, digest = await _on_the_well(live)
    statement, args = {
        "assign_a_well": (ASSIGN_SQL, (live["source"], VALID_FROM)),
        "add_a_second_well": (ASSIGN_SQL, (live["other_source"], VALID_FROM)),
        "suspend_the_well": (_set("status='suspended'"), ()),
        "remove_the_well": (
            "DELETE FROM field_irrigation_source_assignments WHERE tenant_id=$1 AND field_id=$2",
            (),
        ),
        # The field a row leaves counts as much as the one it goes to.
        "take_the_row": (_set("field_id=$3"), (elsewhere,)),
        "bring_a_row": (
            "UPDATE field_irrigation_source_assignments SET field_id=$2 "
            "WHERE tenant_id=$1 AND field_id=$3",
            (elsewhere,),
        ),
    }[change]
    if change == "bring_a_row":
        await live["admin"].execute(
            ASSIGN_SQL, live["tenant"], elsewhere, live["other_source"], VALID_FROM
        )

    def edit():
        return writer.execute(statement, live["tenant"], target, *args)

    written, commit = _hold_open(monkeypatch)
    reserve = asyncio.create_task(
        _reserve_governed(
            live, target_id=target, start=start, flow="10", ref=f"open-{change}", digest=digest
        )
    )
    await asyncio.wait_for(written.wait(), 10)
    waiting = asyncio.create_task(edit())
    try:
        if statement is ASSIGN_SQL:
            await _until_blocked(live, waiting, writer, live["app"])
        else:
            with pytest.raises(asyncpg.LockNotAvailableError, match="field_water_source_in_use"):
                await asyncio.wait_for(waiting, 5)
    finally:
        commit.set()
        await asyncio.wait({reserve, waiting}, timeout=10)
    assert len((await reserve).reservation_ids) == 2
    assert (await (waiting if statement is ASSIGN_SQL else edit())).endswith(" 1")


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
@pytest.mark.parametrize("case", ["first_well", "second_well"])
async def test_a_reservation_waits_for_an_assignment_not_yet_committed(live, writer, case, outcome):
    """B (first well) and D (a second one): the locked read sees what the writer committed."""
    start, digest = PERIOD_START + HOUR, None
    if case == "first_well":
        target, _ = await _seed_governed_canal(live)
        well, refusal = live["source"], "^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"
    else:
        target, start, digest = await _on_the_well(live)
        well, refusal = live["other_source"], "^AQUIFER_MULTIPLE_WELL_SOURCES$"
    change = writer.transaction()
    await change.start()
    await writer.execute(ASSIGN_SQL, live["tenant"], target, well, VALID_FROM)
    reserve = asyncio.create_task(
        _reserve_governed(live, target_id=target, start=start, flow="10", ref=case, digest=digest)
    )
    try:
        await _until_blocked(live, reserve, live["app"], writer)
    finally:
        await getattr(change, outcome)()
    if outcome == "rollback":
        assert len((await reserve).reservation_ids) == 2
    else:
        with pytest.raises(ValueError, match=refusal):
            await reserve
        assert await _written(live) == (0, 0)


async def test_a_source_cannot_become_a_well_under_an_open_reservation(live, writer, monkeypatch):
    """The fifth interleaving. It is refused at once, not left waiting: see the deadlock tests."""
    target, _, assigned = await _on_a_canal(live)
    written, commit = _hold_open(monkeypatch)
    reserve = asyncio.create_task(
        _reserve_governed(live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="open")
    )
    await asyncio.wait_for(written.wait(), 10)
    try:
        for statement, args in (
            (RETYPE_SQL, ("well",)),
            ("DELETE FROM irrigation_water_sources WHERE tenant_id=$1 AND id=$2", ()),
        ):
            with pytest.raises(asyncpg.LockNotAvailableError, match="field_water_source_in_use"):
                await asyncio.wait_for(
                    writer.execute(statement, live["tenant"], assigned, *args), 5
                )
        # What does not change which water it is does not wait for anyone.
        renamed = "UPDATE irrigation_water_sources SET name='renamed' WHERE tenant_id=$1 AND id=$2"
        assert await writer.execute(renamed, live["tenant"], assigned) == "UPDATE 1"
    finally:
        commit.set()
        await asyncio.wait({reserve}, timeout=10)
    assert len((await reserve).reservation_ids) == 2
    assert await writer.execute(RETYPE_SQL, live["tenant"], assigned, "well") == "UPDATE 1"


async def test_a_reservation_waits_for_a_source_becoming_a_well(live, writer):
    target, _, assigned = await _on_a_canal(live)
    async with writer.transaction():
        await writer.execute(RETYPE_SQL, live["tenant"], assigned, "well")
        reserve = asyncio.create_task(
            _reserve_governed(
                live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="retyped"
            )
        )
        await _until_blocked(live, reserve, live["app"], writer)
    with pytest.raises(ValueError, match="^AQUIFER_FIELD_SOURCE_BINDING_REQUIRED$"):
        await reserve
    assert await _written(live) == (0, 0)


async def test_a_source_changes_type_only_after_an_assignment_to_it_is_committed(live, writer):
    """Before that commit the change could not see the new field, so it would not lock it."""
    target, _, assigned = await _on_a_canal(live)
    fresh, admin = f"aq-fresh-{uuid4()}", live["admin"]
    watch = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
    try:
        async with writer.transaction():
            await writer.execute(ASSIGN_SQL, live["tenant"], fresh, assigned, VALID_FROM)

            async def retype():
                async with admin.transaction():
                    await admin.execute(RETYPE_SQL, live["tenant"], assigned, "well")
                    return await watch.fetch(
                        "SELECT f FROM unnest($2::text[]) f WHERE NOT pg_try_advisory_lock("
                        "hashtextextended('field-water-source:' || $1::uuid || ':' || f, 0))",
                        live["tenant"],
                        [target, fresh, "another-field"],
                    )

            async def until_done():
                # PostgreSQL wakes the waiter a moment before it frees the writer's field lock. A
                # refusal then names the new field, which is what must have been seen.
                while True:
                    try:
                        return await retype()
                    except asyncpg.LockNotAvailableError as refused:
                        assert fresh in refused.detail
                        await asyncio.sleep(0.02)

            edit = asyncio.create_task(until_done())
            await _until_blocked({"admin": watch}, edit, admin, writer)
        locked = {row["f"] for row in await asyncio.wait_for(edit, 10)}
        assert locked == {target, fresh}
    finally:
        await watch.close()


@pytest.mark.parametrize("isolation", ["repeatable_read", "serializable"])
async def test_a_source_changes_type_in_read_committed_only(live, writer, isolation):
    """An older snapshot misses an assignment committed since, so its field would not be locked."""
    target, _, assigned = await _on_a_canal(live)
    fresh = f"aq-fresh-{uuid4()}"
    with pytest.raises(asyncpg.InvalidTransactionStateError, match="requires_read_committed") as no:
        async with writer.transaction(isolation=isolation):
            await writer.fetchval("SELECT count(*) FROM field_irrigation_source_assignments")
            await live["admin"].execute(ASSIGN_SQL, live["tenant"], fresh, assigned, VALID_FROM)
            await writer.execute(RETYPE_SQL, live["tenant"], assigned, "well")
    assert "READ COMMITTED" in no.value.hint
    async with writer.transaction(isolation=isolation):  # what is not the type is not refused
        await writer.execute(
            "UPDATE irrigation_water_sources SET name='renamed' WHERE tenant_id=$1 AND id=$2",
            live["tenant"],
            assigned,
        )
    assert await writer.execute(RETYPE_SQL, live["tenant"], assigned, "well") == "UPDATE 1"


async def test_the_entry_point_asks_the_gate_before_it_takes_the_fields_lock(
    live, writer, monkeypatch
):
    from api import irrigation_activation_gate as gate

    target, start, digest = await _on_the_well(live)
    free = []

    async def enforce(**_):
        free.append(
            await writer.fetchval(
                "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                f"field-water-source:{live['tenant']}:{target}",
            )
        )

    monkeypatch.setattr(gate, "enforce_or_raise", enforce)
    await _reserve_governed(
        live, target_id=target, start=start, flow="10", ref="gate-first", digest=digest
    )
    assert free == [True]


async def test_a_change_met_halfway_never_deadlocks_the_reservation(live, writer, monkeypatch):
    """The reservation holds the field and wants the source row, the change holds the row."""
    from api import irrigation_source_binding as budget

    target, start, digest = await _on_the_well(live)
    original, refused = budget._field_well_source, []

    async def change_then_go_on(conn, *args):
        source = await original(conn, *args)
        with pytest.raises(asyncpg.LockNotAvailableError) as error:
            await asyncio.wait_for(
                writer.execute(RETYPE_SQL, live["tenant"], live["source"], "canal"), 5
            )
        refused.append(error.value.detail)
        return source

    monkeypatch.setattr(budget, "_field_well_source", change_then_go_on)
    outcome = await _reserve_governed(
        live, target_id=target, start=start, flow="10", ref="halfway", digest=digest
    )
    assert len(outcome.reservation_ids) == 2
    assert refused and target in refused[0]


async def test_many_writers_and_reservations_never_deadlock(live, writer, monkeypatch):
    """The platform's order and raw SQL together, on two fields of one source."""
    from api.idempotency import WriteInProgress
    from api.irrigation_source_binding import lock_field_water_sources

    _, adapter, _, _ = _modules()
    start, digest = (await _on_the_well(live))[1:]
    tenant, source, second = live["tenant"], live["source"], live["other_source"]
    admin = live["admin"]
    seen, rounds = [], 25

    async def reservations():
        for turn in range(rounds):
            try:
                await _reserve_governed(
                    live, target_id=live["f1"], start=start, flow="1", ref=f"t{turn}", digest=digest
                )
                seen.append("reserved")
            except (ValueError, WriteInProgress, adapter.CapacityNotAdmissible) as exc:
                seen.append(str(exc))

    async def platform_writer():
        for turn in range(rounds):
            async with writer.transaction():
                await lock_field_water_sources(writer, tenant, live["f1"])
                await writer.fetch(
                    "SELECT 1 FROM irrigation_water_sources WHERE tenant_id=$1 ORDER BY name FOR SHARE",
                    tenant,
                )
                await writer.execute(
                    _set("water_source_id=$3"),
                    tenant,
                    live["f1"],
                    second if turn % 2 else source,
                )

    async def raw_writer():
        for turn in range(rounds):
            try:
                await admin.execute(RETYPE_SQL, tenant, source, "canal" if turn % 2 else "well")
                seen.append("retyped")
            except asyncpg.LockNotAvailableError:
                seen.append("busy")
            try:
                await admin.execute(_set("note='seen'"), tenant, live["f1"])
                seen.append("noted")
            except asyncpg.LockNotAvailableError:
                seen.append("busy")

    # A deadlock is an exception here (40P01) and fails the gather.
    await asyncio.wait_for(asyncio.gather(reservations(), platform_writer(), raw_writer()), 60)
    assert len(seen) == 3 * rounds, seen


async def test_a_stuck_writer_delays_a_reservation_by_the_short_wait_only(live, writer):
    from api.idempotency import LOCK_WAIT_S, WriteInProgress

    target, _ = await _seed_governed_canal(live)
    clock = asyncio.get_running_loop().time
    async with writer.transaction():
        await writer.execute(ASSIGN_SQL, live["tenant"], target, live["source"], VALID_FROM)
        began = clock()
        with pytest.raises(WriteInProgress):
            stuck = _reserve_governed(
                live, target_id=target, start=PERIOD_START + HOUR, flow="10", ref="stuck"
            )
            await asyncio.wait_for(stuck, LOCK_WAIT_S + 8)
        assert LOCK_WAIT_S - 0.5 < clock() - began < LOCK_WAIT_S + 5
        # Another field, and the same field id of another tenant, are other water.
        for tenant, field in ((live["tenant"], live["f2"]), (uuid4(), target)):
            assert await live["admin"].fetchval(
                "SELECT pg_try_advisory_xact_lock("
                "hashtextextended('field-water-source:' || $1::uuid || ':' || $2::text, 0))",
                tenant,
                field,
            )
    assert await _written(live) == (0, 0)


async def test_a_tenant_written_in_capitals_is_the_same_field(live, writer):
    """The triggers build the key from the uuid, so the platform's must not follow its caller."""
    from api.idempotency import WriteInProgress
    from api.irrigation_source_binding import lock_field_water_sources

    target, _, _ = await _on_the_well(live)
    capitals = str(live["tenant"]).upper()
    async with writer.transaction():
        await writer.execute(_set("note='seen'"), live["tenant"], target)
        async with live["app"].transaction():
            with pytest.raises(WriteInProgress):
                await lock_field_water_sources(live["app"], capitals, target, wait=False)


async def test_settling_used_water_never_waits_for_a_change_of_the_source(live, writer):
    budget, _, _, lifecycle = _modules()
    target, start, digest = await _on_the_well(live)
    outcome = await _reserve_governed(
        live, target_id=target, start=start, flow="100", ref="to-settle", digest=digest
    )
    app, tenant = live["app"], live["tenant"]
    charged = await app.fetchval(
        "SELECT reservation_id FROM irrigation_resource_reservations "
        "WHERE evaluation_id=$1::uuid AND resource_node_id=$2",
        outcome.evaluation_id,
        live["n1"],
    )
    async with writer.transaction():
        await writer.execute(
            _set("status='suspended'"),
            tenant,
            target,
        )
        async with app.transaction():
            await app.execute("SET LOCAL lock_timeout = '1ms'")
            await lifecycle.transition(
                app,
                tenant_id=tenant,
                reservation_id=charged,
                target_state="active",
                reason="started",
                correlation_id=tenant,
            )
            settled = await budget.settle_aquifer_reservation(
                app, tenant_id=str(tenant), reservation_id=charged, proven_m3=Decimal("40")
            )
    assert settled.proven_m3 == Decimal("40")


def _body(path: Path) -> str:
    sql = path.read_text(encoding="utf-8")
    assert sql.count("\nBEGIN;\n") == 1 and sql.endswith("COMMIT;\n")
    return sql.replace("\nBEGIN;\n", "\n").removesuffix("COMMIT;\n")


async def test_v353_goes_down_and_up_again_and_keeps_every_row(live):
    """In one transaction that is rolled back: the database keeps the lock for everyone else."""
    admin = live["admin"]
    objects = (
        "SELECT (SELECT count(*) FROM pg_trigger WHERE tgname IN ('trg_field_source_assignment_lock',"
        "'trg_water_source_identity_lock')) || '/' || "
        "(SELECT count(*) FROM pg_proc WHERE proname IN ('field_source_assignment_lock',"
        "'water_source_identity_lock'))"
    )
    rows = "SELECT count(*) FROM field_irrigation_source_assignments"
    assert await admin.fetchval(objects) == "2/2"
    before = await admin.fetchval(rows)
    change = admin.transaction()
    await change.start()
    try:
        for _ in range(2):
            await admin.execute(_body(LOCK_MIGRATION.with_suffix(".down.sql")))
            assert await admin.fetchval(objects) == "0/0"
        for _ in range(2):
            await admin.execute(_body(LOCK_MIGRATION))
            assert await admin.fetchval(objects) == "2/2"
        assert await admin.fetchval(rows) == before
    finally:
        await change.rollback()
