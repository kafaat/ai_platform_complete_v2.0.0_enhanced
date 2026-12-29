"""Harvest custody integrity and the market lot link (live PG, v278).

Owner decisions 2 and 3 (2026-11-15). Drives a migrated Postgres through the restricted
NOBYPASSRLS application role, never a fake connection:

* custody_chain_events: UPDATE, DELETE and TRUNCATE are refused by v278's triggers;
* harvest_lots: identity and quantity are immutable, status stays writable; a lot with custody
  events cannot be deleted, and a field with lots cannot be deleted (ON DELETE RESTRICT, which
  used to be CASCADE and erased the chain);
* the platform's field guard (``api.field_context.refuse_if_fields_have_harvest_lots``) answers 409 before the DELETE;
* creating a market listing with ``harvest_lot_id`` (the platform's internal route, which the
  market MCP server calls; DW-02): a listing up to the lot's remainder passes, beyond it 409,
  custody sales and active listings both count, a sold lot is refused and another tenant's lot
  is 404 (RLS).

Negative controls disable each v278 trigger inside a rolled-back owner transaction and show the
refused write then passes, so the refusals measured here come from v278. Rows are seeded by the
schema owner (the restricted role only does what the services do).
"""

from __future__ import annotations

import asyncio
import importlib
import os
import secrets
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
_CERTIFICATION_REQUIRED = os.getenv("HARVEST_CUSTODY_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    from fastapi import HTTPException
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    pytest.importorskip("fastapi")
    from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
MCP_DIR = ROOT / "services" / "mcp_servers"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
T1 = str(uuid.uuid4())
T2 = str(uuid.uuid4())


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        has = await conn.fetchval(
            "SELECT count(*) FROM pg_trigger WHERE tgname = 'custody_chain_events_immutable'"
        )
        col = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'market_sales_listings' AND column_name = 'harvest_lot_id'"
        )
        return "" if has and col else "v278 not applied"
    finally:
        await conn.close()


_SKIP = asyncio.run(_probe())
if _SKIP and _CERTIFICATION_REQUIRED:
    raise RuntimeError(f"HARVEST_CUSTODY_CERTIFICATION_REQUIRED=1 but no v278 database: {_SKIP}")
# A marker, not a module-level skip: outside the integration run (-m unit) these tests are
# deselected rather than reported as a collection skip (unit_skip_inventory_guard).
pytestmark.append(
    pytest.mark.skipif(bool(_SKIP), reason=f"declared skip (not a pass): no v278 database: {_SKIP}")
)


async def _role_enforces_rls() -> bool:
    conn = await asyncpg.connect(DSN)
    try:
        return not await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
    finally:
        await conn.close()


# The shared integration run connects as the schema owner (RLS bypassed); the certifying step
# uses the restricted NOBYPASSRLS role. Cross-tenant assertions only mean something under RLS.
_RLS_ENFORCED = (not _SKIP) and asyncio.run(_role_enforces_rls())
if _CERTIFICATION_REQUIRED and not _RLS_ENFORCED:
    raise RuntimeError("HARVEST_CUSTODY_CERTIFICATION_REQUIRED=1 needs a NOBYPASSRLS role")
_NEEDS_RLS = pytest.mark.skipif(
    not _RLS_ENFORCED, reason="role bypasses RLS; certified on the restricted role step"
)


def _run(coro):
    return asyncio.run(coro)


async def _app(tenant: str):
    conn = await asyncpg.connect(DSN)
    await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
    return conn


async def _seed(tenant: str, *, lot_kg: float = 1000, sales_kg: float | None = None) -> dict:
    """Owner seeds a field, a lot and its harvest event (and optionally a sale)."""
    field_id = "f_" + uuid.uuid4().hex[:12]
    lot_id = "hl_" + uuid.uuid4().hex[:16]
    admin = await asyncpg.connect(ADMIN_DSN)
    try:
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            field_id,
            tenant,
        )
        await admin.execute(
            "INSERT INTO harvest_lots (harvest_lot_id, tenant_id, field_id, harvest_date, quantity_kg) "
            "VALUES ($1, $2::uuid, $3, $4, $5)",
            lot_id,
            tenant,
            field_id,
            date(2026, 10, 1),
            lot_kg,
        )
        await admin.execute(
            "INSERT INTO custody_chain_events (tenant_id, harvest_lot_id, event_type, quantity_kg, occurred_at) "
            "VALUES ($1::uuid, $2, 'harvest', $3, $4)",
            tenant,
            lot_id,
            lot_kg,
            datetime(2026, 10, 1, tzinfo=UTC),
        )
        if sales_kg is not None:
            await admin.execute(
                "INSERT INTO custody_chain_events (tenant_id, harvest_lot_id, event_type, quantity_kg, occurred_at) "
                "VALUES ($1::uuid, $2, 'sales', $3, $4)",
                tenant,
                lot_id,
                sales_kg,
                datetime(2026, 10, 5, tzinfo=UTC),
            )
    finally:
        await admin.close()
    return {"field_id": field_id, "lot_id": lot_id}


async def _expect_sqlstate(coro, state: str) -> None:
    with pytest.raises(asyncpg.PostgresError) as err:
        await coro
    assert err.value.sqlstate == state, (err.value.sqlstate, str(err.value))


# ── custody events are append-only ──────────────────────────────────────────────────────────
def test_custody_events_cannot_be_updated_deleted_or_truncated():
    async def go():
        s = await _seed(T1)
        app = await _app(T1)
        try:
            n = await app.fetchval(
                "SELECT count(*) FROM custody_chain_events WHERE harvest_lot_id = $1", s["lot_id"]
            )
            assert n == 1  # visible to its tenant, so the refusals below are not RLS
            await _expect_sqlstate(
                app.execute(
                    "UPDATE custody_chain_events SET quantity_kg = 1 WHERE harvest_lot_id = $1",
                    s["lot_id"],
                ),
                "55000",
            )
            await _expect_sqlstate(
                app.execute(
                    "DELETE FROM custody_chain_events WHERE harvest_lot_id = $1", s["lot_id"]
                ),
                "55000",
            )
        finally:
            await app.close()
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            tr = admin.transaction()
            await tr.start()
            try:
                # Even the owner's TRUNCATE is refused by the statement trigger.
                # Include v331's direct FK child in this rolled-back probe. Otherwise
                # PostgreSQL rejects the statement before the v278 trigger is reached.
                child = await admin.fetchval("SELECT to_regclass('farm_revenue_records')")
                sql = "TRUNCATE custody_chain_events"
                if child:
                    sql += ", farm_revenue_records"
                await _expect_sqlstate(admin.execute(sql), "55000")
            finally:
                await tr.rollback()
        finally:
            await admin.close()

    _run(go())


def test_negative_control_without_the_trigger_the_update_passes():
    async def go():
        s = await _seed(T1)
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            tr = admin.transaction()
            await tr.start()
            await admin.execute(
                "ALTER TABLE custody_chain_events DISABLE TRIGGER custody_chain_events_immutable"
            )
            status = await admin.execute(
                "UPDATE custody_chain_events SET quantity_kg = 1 WHERE harvest_lot_id = $1",
                s["lot_id"],
            )
            assert status == "UPDATE 1"
            await tr.rollback()
        finally:
            await admin.close()

    _run(go())


# ── lots: immutable identity, no cascading erasure ──────────────────────────────────────────
def test_lot_identity_is_immutable_but_status_is_writable():
    async def go():
        s = await _seed(T1)
        app = await _app(T1)
        try:
            for col, val in (
                ("quantity_kg", 5),
                ("field_id", "f_other"),
                ("harvest_date", date(2026, 9, 1)),
            ):
                await _expect_sqlstate(
                    app.execute(
                        f"UPDATE harvest_lots SET {col} = $1 WHERE harvest_lot_id = $2",
                        val,
                        s["lot_id"],
                    ),
                    "55000",
                )
            ok = await app.execute(
                "UPDATE harvest_lots SET status = 'stored' WHERE harvest_lot_id = $1", s["lot_id"]
            )
            assert ok == "UPDATE 1"
        finally:
            await app.close()
        admin = await asyncpg.connect(ADMIN_DSN)
        try:  # negative control
            tr = admin.transaction()
            await tr.start()
            await admin.execute(
                "ALTER TABLE harvest_lots DISABLE TRIGGER harvest_lots_identity_immutable"
            )
            assert (
                await admin.execute(
                    "UPDATE harvest_lots SET quantity_kg = 5 WHERE harvest_lot_id = $1", s["lot_id"]
                )
                == "UPDATE 1"
            )
            await tr.rollback()
        finally:
            await admin.close()

    _run(go())


def test_a_lot_with_custody_events_and_a_field_with_lots_are_not_deleted():
    async def go():
        s = await _seed(T1)
        app = await _app(T1)
        try:
            restrict_state = "23001" if app.get_server_version().major >= 18 else "23503"
            await _expect_sqlstate(
                app.execute("DELETE FROM harvest_lots WHERE harvest_lot_id = $1", s["lot_id"]),
                restrict_state,
            )
            await _expect_sqlstate(
                app.execute("DELETE FROM fields WHERE field_id = $1", s["field_id"]), restrict_state
            )
            assert (
                await app.fetchval(
                    "SELECT count(*) FROM custody_chain_events WHERE harvest_lot_id = $1",
                    s["lot_id"],
                )
                == 1
            )
            fks = dict(
                await app.fetch(
                    "SELECT conname, confdeltype::text FROM pg_constraint WHERE conname IN "
                    "('harvest_lots_field_id_fkey', 'custody_chain_events_harvest_lot_id_fkey')"
                )
            )
            assert set(fks.values()) == {"r"}, fks  # RESTRICT, was CASCADE ('c')
        finally:
            await app.close()

    _run(go())


def test_the_platform_field_guard_answers_409_before_the_delete():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    from api.field_context import refuse_if_fields_have_harvest_lots

    async def go():
        s = await _seed(T1)
        empty = "f_" + uuid.uuid4().hex[:12]
        app = await _app(T1)
        try:
            with pytest.raises(HTTPException) as err:
                await refuse_if_fields_have_harvest_lots(app, [s["field_id"]], "الحذف")
            assert err.value.status_code == 409
            await refuse_if_fields_have_harvest_lots(app, [empty], "الحذف")  # no lots: passes
        finally:
            await app.close()

    _run(go())


def test_a_harvest_never_holds_the_season_while_the_field_is_being_deleted():
    """Deletion locks the field, then its seasons: in the other order each waits for the other."""
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
    from api import harvest_models as hr
    from api.idempotency import LOCK_WAIT_S, WriteInProgress
    from core.canonical_schemas import UserRole, UserSchema

    async def go():
        seeded = await _seed(T1)
        field, season, farm = seeded["field_id"], "s_" + uuid.uuid4().hex[:12], uuid.uuid4().hex
        admin, app = await asyncpg.connect(ADMIN_DSN), await _app(T1)
        await admin.execute(
            "INSERT INTO farms(farm_id, tenant_id, name) VALUES ($1, $2::uuid, 'farm')", farm, T1
        )
        await admin.execute(
            "UPDATE fields SET farm_id = $2, area_ha = 2 WHERE field_id = $1", field, farm
        )
        await admin.execute(
            "INSERT INTO seasons(season_id, field_id, tenant_id, crops, sowing_date, season_end, status)"
            " VALUES ($1, $2, $3::uuid, '[\"wheat\"]', $4, $5, 'closed')",
            season,
            field,
            T1,
            date(2026, 5, 1),
            date(2026, 10, 1),
        )
        owner = UserSchema(str(uuid.uuid4()), T1, UserRole.OWNER, "owner")

        async def weigh():
            async with app.transaction():
                read = await hr._harvest_records(app, owner, (T1, field, season), lock=True)
                # The rest of the transaction keeps the limit it had.
                assert await app.fetchval("SHOW lock_timeout") == "0"
                return read

        deletion = admin.transaction()
        await deletion.start()
        harvest = None
        try:
            me = await admin.fetchval("SELECT pg_backend_pid()")
            await admin.execute("SELECT 1 FROM fields WHERE field_id = $1 FOR UPDATE", field)
            harvest = asyncio.create_task(weigh())
            for _ in range(100):
                if await admin.fetchval(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted"
                    " AND $1 = ANY(pg_blocking_pids(pid))",
                    me,
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("the harvest never waited for the field")
            await admin.execute("SET LOCAL lock_timeout = '1s'")
            assert await admin.fetchval(
                "SELECT 1 FROM seasons WHERE season_id = $1 FOR UPDATE", season
            )
        finally:
            await deletion.rollback()
            if harvest is not None:
                read, *_ = await asyncio.wait_for(harvest, 10)
        assert read["season_id"] == season

        lots = sorted("lot_" + uuid.uuid4().hex[:12] for _ in range(2))
        await admin.executemany(
            "INSERT INTO harvest_lots(harvest_lot_id, tenant_id, field_id, season_id, crop,"
            " harvest_date, quantity_kg) VALUES ($1, $2::uuid, $3, $4, 'wheat', $5, 10)",
            [(lot, T1, field, season, date(2026, 9, 1)) for lot in reversed(lots)],
        )
        # The limit went with its transaction: the connection returns to the pool without it.
        assert await app.fetchval("SHOW lock_timeout") == "0"

        # What is held for long is not waited for without a limit, and costs the harvest nothing.
        # An edit of the field (its area, its farm) is waited for like its deletion.
        for held in (
            "fields WHERE field_id = $1 FOR UPDATE",
            "fields WHERE field_id = $1 FOR NO KEY UPDATE",
            "seasons WHERE field_id = $1 FOR SHARE",
            "seasons WHERE field_id = $1 FOR NO KEY UPDATE",
            f"harvest_lots WHERE field_id = $1 AND harvest_lot_id = '{lots[-1]}' FOR SHARE",
        ):
            holder = admin.transaction()
            await holder.start()
            try:
                await admin.execute("SELECT 1 FROM " + held, field)
                with pytest.raises(WriteInProgress):
                    await asyncio.wait_for(weigh(), LOCK_WAIT_S + 5)
                # Reading the review asks for no lock, so nobody's edit holds it back.
                async with app.transaction():
                    await asyncio.wait_for(
                        hr._harvest_records(app, owner, (T1, field, season), lock=False),
                        LOCK_WAIT_S + 5,
                    )
            finally:
                await holder.rollback()

        # Two harvests that share lots ask for them in one order, whatever order they lie in: one
        # that waits for the first holds none of the later ones.
        holder, harvest = admin.transaction(), None
        await holder.start()
        try:
            me = await admin.fetchval("SELECT pg_backend_pid()")
            one = "SELECT 1 FROM harvest_lots WHERE harvest_lot_id = $1 FOR UPDATE"
            await admin.execute(one, lots[0])
            harvest = asyncio.create_task(weigh())
            for _ in range(100):
                if await admin.fetchval(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted"
                    " AND $1 = ANY(pg_blocking_pids(pid))",
                    me,
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("the harvest never waited for the lot")
            await admin.execute(one + " NOWAIT", lots[1])
        finally:
            await holder.rollback()
            if harvest is not None:
                await asyncio.wait_for(harvest, 10)
        read, weighed, _ = await weigh()
        assert read["season_id"] == season and [x["harvest_lot_id"] for x in weighed] == lots
        await app.close()
        await admin.close()

    _run(go())


@pytest.mark.parametrize("reader", ["income with its own receipt", "yield history"])
def test_a_reader_of_field_and_season_asks_for_the_field_first(reader):
    """``FOR SHARE OF f,s`` locks in the order it is written, and a deletion holds the field."""
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
    from api import harvest_models as hr
    from api.farm_ledger_amounts import RevenueRecordIn
    from api.field_models import FieldRecommendationRequest
    from core.canonical_schemas import UserRole, UserSchema

    async def go():
        seeded = await _seed(T1)
        field, season, farm = seeded["field_id"], "s_" + uuid.uuid4().hex[:12], uuid.uuid4().hex
        admin, app = await asyncpg.connect(ADMIN_DSN), await _app(T1)
        # Its own connection: ``admin`` may still be ending the deletion when the reader goes on.
        editor = await asyncpg.connect(ADMIN_DSN)
        owner = UserSchema(str(uuid.uuid4()), T1, UserRole.OWNER, "owner")
        reading = None
        try:
            await admin.execute(
                "INSERT INTO farms(farm_id, tenant_id, name) VALUES ($1, $2::uuid, 'farm')",
                farm,
                T1,
            )
            await admin.execute(
                "UPDATE fields SET farm_id = $2, area_ha = 2 WHERE field_id = $1", field, farm
            )
            await admin.execute(
                "INSERT INTO seasons(season_id, field_id, tenant_id, crops, sowing_date, status)"
                " VALUES ($1, $2, $3::uuid, '[\"wheat\"]', $4, 'active')",
                season,
                field,
                T1,
                date(2026, 12, 1),
            )
            if reader != "yield history":  # the seal is what writes down the season's farm
                await admin.execute(
                    "UPDATE seasons SET harvest_digest = $2 WHERE season_id = $1", season, "0" * 64
                )

            async def ask():
                if reader == "yield history":
                    req = FieldRecommendationRequest(field_id=field, farm_id=farm, crop="wheat")
                    now = await app.fetchval("SELECT now()")
                    return await hr._load_history(app, owner, req, season, now)
                income = RevenueRecordIn(
                    season_id=season,
                    field_id=field,
                    revenue_date=date(2026, 12, 5),
                    amount=5,
                    currency="YER",
                    distinct_receipt_line="straw",
                    distinct_from_receipt_line="grain",
                )
                return await income.insert_args(app, owner, "rev")

            async def read():
                async with app.transaction():
                    await ask()
                    # Both rows stay held until the reader is done, not the field alone, and against
                    # an ordinary edit too, which asks for less than a deletion.
                    for row in ("fields WHERE field_id = $1", "seasons WHERE field_id = $1"):
                        with pytest.raises(asyncpg.LockNotAvailableError):
                            await editor.execute(
                                f"SELECT 1 FROM {row} FOR NO KEY UPDATE NOWAIT", field
                            )

            deletion = admin.transaction()
            await deletion.start()
            try:
                me = await admin.fetchval("SELECT pg_backend_pid()")
                await admin.execute("SELECT 1 FROM fields WHERE field_id = $1 FOR UPDATE", field)
                reading = asyncio.create_task(read())
                for _ in range(200):
                    if await admin.fetchval(
                        "SELECT count(*) FROM pg_locks WHERE NOT granted"
                        " AND $1 = ANY(pg_blocking_pids(pid))",
                        me,
                    ):
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("the reader never waited for the field")
                await admin.execute("SET LOCAL lock_timeout = '1s'")
                assert await admin.fetchval(
                    "SELECT 1 FROM seasons WHERE season_id = $1 FOR UPDATE", season
                )
            finally:
                await deletion.rollback()
            await asyncio.wait_for(reading, 10)
        finally:
            await app.close()
            await admin.close()
            await editor.close()

    _run(go())


# ── market listings are checked against the lot ─────────────────────────────────────────────
@pytest.fixture()
def market(monkeypatch):
    """DW-02: the platform creates listings (POST /internal/market/sales-listings); the market
    MCP server only calls it. The route's handler runs here in-process on the live database,
    its signed-tenant check stubbed (covered by tests_v9/test_internal_tenant_assertion_w0_05.py)."""
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
    try:
        import api.main as main
        import api.routers.harvest_traceability as route
    except Exception:
        if _CERTIFICATION_REQUIRED:
            raise
        pytest.skip("platform not importable here")
    monkeypatch.setattr(route, "verify_platform_internal_tenant", lambda _request, tenant: tenant)
    return main, route


def _listing(market, tenant: str, lot_id: str, qty: float):
    main, route = market

    async def go():
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        saved = main._DB_POOL
        main._DB_POOL = pool
        try:
            req = route.MarketListingCreateRequest(
                tenant_id=tenant,
                crop_type="wheat",
                quantity_kg=qty,
                price_per_kg_usd=0.5,
                harvest_lot_id=lot_id,
            )
            out = await route.internal_create_market_listing(req, None)
            return {**out, "harvest_lot_id": lot_id}
        finally:
            main._DB_POOL = saved
            await pool.close()

    return _run(go())


def test_a_listing_cannot_offer_more_than_the_lot_still_holds(market):
    s = _run(_seed(T1, lot_kg=1000, sales_kg=300))  # 700 left after the custody sale
    first = _listing(market, T1, s["lot_id"], 500)
    assert first["harvest_lot_id"] == s["lot_id"]
    with pytest.raises(HTTPException) as err:
        _listing(market, T1, s["lot_id"], 250)  # 700 - 500 active = 200 left
    assert err.value.status_code == 409
    assert _listing(market, T1, s["lot_id"], 200)["status"] == "active"


def test_a_sold_lot_is_refused(market):
    s = _run(_seed(T1))

    async def mark_sold():
        app = await _app(T1)
        try:
            await app.execute(
                "UPDATE harvest_lots SET status = 'sold' WHERE harvest_lot_id = $1", s["lot_id"]
            )
        finally:
            await app.close()

    _run(mark_sold())
    with pytest.raises(HTTPException) as err:
        _listing(market, T1, s["lot_id"], 1)
    assert err.value.status_code == 409


@_NEEDS_RLS
def test_another_tenant_cannot_see_or_list_this_tenants_lot(market):
    """RLS: the guard answers as for a field without lots, the market as for a missing lot."""
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    from api.field_context import refuse_if_fields_have_harvest_lots

    s = _run(_seed(T1))

    async def probe():
        other = await _app(T2)
        try:
            await refuse_if_fields_have_harvest_lots(other, [s["field_id"]], "الحذف")
        finally:
            await other.close()

    _run(probe())
    with pytest.raises(HTTPException) as err:
        _listing(market, T2, s["lot_id"], 1)
    assert err.value.status_code == 404


def test_a_custody_sale_respects_active_listings_and_fulfils_its_own():
    """Review of #1497: a listing reserved 500 of 1000 kg, then a 1000 kg custody sale passed and
    left the offer above the physical remainder. The sale path now counts active listings; a sale
    naming its listing (event_details.listing_id) is not blocked by it and closes it."""
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
    from api.routers.harvest_traceability import _listing_reservation
    from core.engines.harvest_traceability import custody_event_refusal

    s = _run(_seed(T1, lot_kg=1000))
    other = _run(_seed(T1, lot_kg=10))

    async def seed_listing(lot_id: str, qty: float) -> dict:
        # Seeded by the schema owner so this test measures only the custody sale path.
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            lid = await admin.fetchval(
                "INSERT INTO market_sales_listings (tenant_id, crop_type, quantity_kg, "
                "price_per_kg_usd, status, harvest_lot_id) VALUES ($1::uuid, 'wheat', $2, 0.5, "
                "'active', $3) RETURNING listing_id",
                T1,
                qty,
                lot_id,
            )
        finally:
            await admin.close()
        return {"listing_id": str(lid)}

    listing = _run(seed_listing(s["lot_id"], 500))
    foreign = _run(seed_listing(other["lot_id"], 5))

    def refusal(qty, reserved):
        return custody_event_refusal(
            event_type="sales",
            occurred_at=datetime(2026, 10, 5, tzinfo=UTC),
            quantity_kg=qty,
            lot_quantity_kg=1000,
            harvest_date=date(2026, 10, 1),
            last_occurred_at=None,
            outgoing_kg_so_far=0,
            reserved_kg=reserved,
        )

    async def go():
        app = await _app(T1)
        try:
            reserved, lid = await _listing_reservation(app, s["lot_id"], "sales", {})
            assert float(reserved) == 500 and lid is None
            assert refusal(1000, reserved) is not None  # would oversell the open offer
            assert refusal(500, reserved) is None
            own, lid = await _listing_reservation(
                app, s["lot_id"], "sales", {"listing_id": listing["listing_id"]}
            )
            assert float(own) == 0 and lid == listing["listing_id"]
            with pytest.raises(HTTPException) as err:  # another lot's listing cannot be named
                await _listing_reservation(
                    app, s["lot_id"], "sales", {"listing_id": foreign["listing_id"]}
                )
            assert err.value.status_code == 409
            storage, _ = await _listing_reservation(app, s["lot_id"], "storage", {})
            assert storage == 0  # only sales consume stock
        finally:
            await app.close()

    _run(go())


def test_before_v278_a_custody_sale_reserves_nothing_and_naming_a_listing_is_503(monkeypatch):
    """Code ships before the migration. In a rolled-back owner transaction without
    market_sales_listings.harvest_lot_id, a custody sale must not query the missing column: it
    reserves nothing, and naming a listing answers 503 rather than failing on the column. After
    the rollback the column is detected again, with no restart."""
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
    import api.routers.harvest_traceability as route

    s = _run(_seed(T1, lot_kg=1000))
    monkeypatch.setattr(route, "_listing_lot_column_present", False)

    async def go():
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            tx = admin.transaction()
            await tx.start()
            try:
                await admin.execute("ALTER TABLE market_sales_listings DROP COLUMN harvest_lot_id")
                assert await route._listing_reservation(admin, s["lot_id"], "sales", {}) == (
                    0,
                    None,
                )
                with pytest.raises(HTTPException) as err:
                    await route._listing_reservation(
                        admin, s["lot_id"], "sales", {"listing_id": str(uuid.uuid4())}
                    )
                assert err.value.status_code == 503
                assert route._listing_lot_column_present is False  # absence is never cached
            finally:
                await tx.rollback()
            app = await _app(T1)
            try:
                assert await route._listings_link_lots(app) is True
            finally:
                await app.close()
        finally:
            await admin.close()

    _run(go())


def test_concurrent_listings_cannot_both_take_the_same_remainder(market):
    """DW-02 keeps the lot lock in the owner's transaction: of eight concurrent 300 kg listings
    on a 1000 kg lot, exactly three fit."""
    main, route = market
    s = _run(_seed(T1, lot_kg=1000))

    async def go():
        pool = await asyncpg.create_pool(DSN, min_size=8, max_size=8)
        saved = main._DB_POOL
        main._DB_POOL = pool

        async def one():
            req = route.MarketListingCreateRequest(
                tenant_id=T1,
                crop_type="wheat",
                quantity_kg=300,
                price_per_kg_usd=0.5,
                harvest_lot_id=s["lot_id"],
            )
            try:
                await route.internal_create_market_listing(req, None)
                return 200
            except HTTPException as exc:
                return exc.status_code

        try:
            return await asyncio.gather(*(one() for _ in range(8)))
        finally:
            main._DB_POOL = saved
            await pool.close()

    codes = _run(go())
    assert sorted(codes) == [200, 200, 200, 409, 409, 409, 409, 409], codes
