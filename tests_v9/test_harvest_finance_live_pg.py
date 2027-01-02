"""Finance corrections, mixed ledgers, seal integrity and withheld disclosures on PostgreSQL."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api import harvest_models as harvest_outcomes
from api import harvest_models as hr
from api.harvest_models import CustodyEventCreateRequest
from api.routers import farm_operations_ledger as ledger
from api.routers import harvest_traceability as router
from core.canonical_schemas import UserRole, UserSchema
from fastapi import HTTPException
from live_connection import LiveConnection

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def farm(monkeypatch, request):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated disposable PostgreSQL")
    asyncpg = pytest.importorskip("asyncpg")
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    # Seed in the same rolled-back transaction as the route. The temporary login
    # can assume the platform caller without promoting the shared test account.
    dsn = os.getenv("TEST_DATABASE_ADMIN_URL") or os.environ["TEST_DATABASE_URL"]
    db = await asyncpg.connect(dsn, timeout=5)
    tx = db.transaction()
    await tx.start()
    try:
        if await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"finance_{uuid4().hex}"
            # Some integrity tests deliberately tamper via direct SQL. Exercise
            # route-only workflows with no revenue write or row-lock grant.
            restrict = (
                f'REVOKE INSERT,UPDATE,DELETE ON farm_revenue_records FROM "{role}";'
                if getattr(request, "param", None) == "readonly_revenue"
                else ""
            )
            await db.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'GRANT sahool_r27_call_platform TO "{role}";'
                f"{restrict}"
                f'SET LOCAL SESSION AUTHORIZATION "{role}"'
            )
        field, farm_id, season, lot = (uuid4().hex for _ in range(4))
        tenant = str(uuid4())
        actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
        day = datetime.now(UTC).date() - timedelta(days=5)
        await db.fetchval("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'farm')", farm_id, tenant
        )
        await db.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,area_ha,name) VALUES($1,$2::uuid,$3,2,'field')",
            field,
            tenant,
            farm_id,
        )
        await db.execute(
            """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,season_end,status)
            VALUES($1,$2,$3::uuid,'["wheat"]',$4,$5,'closed')""",
            season,
            field,
            tenant,
            day - timedelta(days=140),
            day,
        )
        await db.execute(
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,season_id,crop,harvest_date,quantity_kg)
                           VALUES($1,$2::uuid,$3,$4,'wheat',$5,4000)""",
            lot,
            tenant,
            field,
            season,
            day,
        )
        await db.execute(
            """INSERT INTO farm_operation_ledger(operation_id,tenant_id,season_id,farm_id,field_id,operation_type,operation_date,cost_amount,currency)
                            VALUES($1,$2::uuid,$3,$4,$5,'harvest',$6,300,'YER')""",
            uuid4().hex,
            tenant,
            season,
            farm_id,
            field,
            day,
        )

        for module in (hr, router):
            monkeypatch.setattr(module, "_emit_domain_event", AsyncMock())
        monkeypatch.setattr(ledger.platform_runtime, "_DB_POOL", LiveConnection(db))
        monkeypatch.setattr(
            harvest_outcomes, "reconcile_harvest_outcomes", AsyncMock(return_value={})
        )

        async def event(sale=True, hour="10"):
            body = CustodyEventCreateRequest(
                event_type="sales" if sale else "harvest",
                quantity_kg=100 if sale else 4000,
                occurred_at=f"{day}T{hour if sale else '08'}:00:00Z",
            )
            return (await router.add_custody_event(lot, body, idem=None, user=actor))[
                "custody_event_id"
            ]

        async def reconcile(user=actor, **kwargs):
            req = hr.HarvestReconciliationRequest(harvested_area_ha=2, lot_ids=[lot], **kwargs)
            return await router.reconcile_field_harvest(field, season, req, user=user)

        async def manual(revenue_date=day, amount=1200, **kwargs):
            req = ledger.RevenueRecordIn(
                season_id=season, field_id=field, revenue_date=revenue_date, amount=amount, **kwargs
            )
            return (await ledger.create_revenue_record(req, user=actor))["revenue_id"]

        async def book(amount, category, currency="YER"):
            await db.execute(
                """INSERT INTO farm_ledger_entries
                (entry_id,tenant_id,client_operation_id,request_digest,entry_type,direction,payment_method,category,
                 amount,currency,occurred_on,farm_id,field_id,season_id,created_by)
                VALUES($1,$2::uuid,$1,repeat('a',64),'income','inflow','cash',$3,$4,$5,$6,$7,$8,$9,'owner')""",
                uuid4().hex,
                tenant,
                category,
                amount,
                currency,
                day,
                farm_id,
                field,
                season,
            )

        async def report(currency=None, **kwargs):
            return await ledger.get_season_profitability(
                season, currency=currency, user=actor, **kwargs
            )

        async def review():
            return await hr.read_harvest_review(db, user=actor, field_id=field, season_id=season)

        yield SimpleNamespace(
            db=db,
            actor=actor,
            farm_id=farm_id,
            field=field,
            season=season,
            lot=lot,
            day=day,
            event=event,
            reconcile=reconcile,
            manual=manual,
            report=report,
            book=book,
            review=review,
        )
    finally:
        await tx.rollback()
        await db.close()


def receipt(eid, ref="invoice-A", **more):
    return dict(custody_event_id=eid, receipt_line=ref, unit_price="12", currency="YER", **more)


@pytest.mark.parametrize("weighed", [True, False])
async def test_existing_unsealed_sale_preserves_ledger_margin(farm, weighed):
    if weighed:
        await farm.event(False)
    await farm.event()
    await farm.manual()
    report = await farm.report()
    assert report["profitability"]["gross_margin"] == 900
    assert report["custody_review_pending"] is True


async def test_profitability_uses_sealed_weight_not_caller_yield(farm):
    await farm.event(False)
    await farm.event()
    await farm.manual()
    unsealed = await farm.report(yield_quantity=1, unit="ton")
    assert unsealed["yield_query_ignored"] is True
    assert unsealed["profitability"]["yield_quantity"] is None
    assert unsealed["profitability"]["cost_per_unit"] is None
    assert unsealed["yield_evidence"] == {"source": None, "quantity_kg": None}

    # Reconciliation can seal physical production independently of a priced sale.
    await farm.reconcile()
    sealed = await farm.report(yield_quantity=1, unit="ton")
    assert sealed["reason"] == "unpriced_custody"
    assert sealed["yield_evidence"] == {"source": "sealed_harvest_lots", "quantity_kg": 4000}


async def test_sealed_harvest_unit_economics_from_shared_record(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.reconcile(sales=[receipt(eid)])
    for query in ({}, {"yield_quantity": 1, "unit": "ton"}):
        report = await farm.report(**query)
        assert report["yield_query_ignored"] is bool(query)
        assert report["yield_evidence"] == {"source": "sealed_harvest_lots", "quantity_kg": 4000}
        p = report["profitability"]
        assert p["gross_margin"] == 900
        assert p["yield_quantity"] == 4000 and p["unit"] == "kg"
        assert p["cost_per_unit"] == pytest.approx(0.075)
        assert p["revenue_per_unit"] == pytest.approx(0.3)
    eco = await ledger.get_economic_state(
        farm.season, area_ha=100, yield_quantity=1, unit="ton", user=farm.actor
    )
    assert eco["yield_query_ignored"] is True
    assert eco["yield_evidence"] == report["yield_evidence"]
    assert eco["area_query_ignored"] is True
    assert eco["area_evidence"] == {"source": "sealed_harvest_field_area", "area_ha": 2.0}
    assert eco["economic_state"]["cost_per_ha"] == 150


@pytest.mark.parametrize("stored", [None, 0])
async def test_a_field_without_an_area_is_not_given_the_callers(farm, stored):
    await farm.db.execute("UPDATE fields SET area_ha=$2 WHERE field_id=$1", farm.field, stored)
    state = await ledger.get_economic_state(farm.season, area_ha=100, user=farm.actor)
    assert state["area_query_ignored"] is True
    assert state["area_evidence"] == {"source": None, "area_ha": None}
    assert state["economic_state"]["cost_per_ha"] is None


async def test_sealed_economic_state_keeps_area_after_field_resize(farm):
    # Before reconciliation the report describes today's stored field area.
    before = await ledger.get_economic_state(farm.season, user=farm.actor)
    assert before["area_evidence"] == {"source": "current_field_area", "area_ha": 2.0}
    assert before["economic_state"]["cost_per_ha"] == 150
    await farm.event(False)
    eid = await farm.event()
    await farm.reconcile(sales=[receipt(eid)])
    snapshot = await farm.db.fetchval(
        "SELECT harvest_field_area_ha FROM seasons WHERE season_id=$1", farm.season
    )
    assert snapshot == 2
    await farm.db.execute("UPDATE fields SET area_ha=5 WHERE field_id=$1", farm.field)
    resized = await ledger.get_economic_state(farm.season, area_ha=100, user=farm.actor)
    assert resized["economic_state"]["cost_per_ha"] == 150
    assert resized["area_evidence"] == {"source": "sealed_harvest_field_area", "area_ha": 2.0}
    assert resized["area_query_ignored"] is True


@pytest.mark.parametrize("farm", ["readonly_revenue"], indirect=True)
async def test_reprice_only_after_reversal_no_replay_can_revert_replacement(farm):
    await farm.event(False)
    eid = await farm.event()
    first = receipt(eid)
    sealed = await farm.reconcile(sales=[first])
    assert sealed["economics"]["gross_margin"] == 900 and sealed["replayed"] is False
    reversal = dict(custody_event_id=eid, receipt_line="void-A", reason="wrong amount")
    reverted = await farm.reconcile(reversals=[reversal])
    assert reverted["economics"]["available"] is False and reverted["replayed"] is False
    assert (await farm.report())["profitability"] is None
    with pytest.raises(HTTPException, match="sale_posting_conflict"):
        await farm.reconcile(sales=[first])
    correction = {
        **receipt(eid, "invoice-B", replaces_receipt_line="invoice-A"),
        "unit_price": "13",
    }
    corrected = await farm.reconcile(sales=[correction])
    assert corrected["economics"]["gross_margin"] == 1000 and corrected["replayed"] is False
    assert (await farm.reconcile(sales=[correction]))["replayed"]
    with pytest.raises(HTTPException) as stale:
        await farm.reconcile(reversals=[reversal])
    assert stale.value.status_code == 409
    assert (await farm.review())["sales"][0]["receipt_line"] == "invoice-B"
    rows = await farm.db.fetch(
        """SELECT harvest_receipt_line,amount,harvest_reversed_amount
                    FROM farm_revenue_records WHERE custody_event_id=$1 ORDER BY 1""",
        eid,
    )
    assert list(map(tuple, rows)) == [("invoice-A", 0, 1200), ("invoice-B", 1300, None)]


async def test_a_harvest_is_sealed_once_by_the_one_who_sealed_it(farm):
    """Who asks again later is not named as the one who weighed, and the change is told once."""
    await farm.event(False)
    hr._emit_domain_event.reset_mock()
    first = await farm.reconcile()
    assert first["replayed"] is False
    assert first["harvest_reconciled_by"] == str(farm.actor.user_id)
    other = UserSchema(str(uuid4()), farm.actor.tenant_id, UserRole.OWNER, "other")
    again = await farm.reconcile(user=other)
    assert again["replayed"] is True
    assert again["harvest_reconciled_by"] == str(farm.actor.user_id)
    (told,) = hr._emit_domain_event.await_args_list
    assert told.args[2:5] == ("SEASON_UPDATED", "season", farm.season)
    assert told.args[5]["harvest_digest"] == first["harvest_digest"]
    assert told.kwargs == {"critical": True}


@pytest.mark.parametrize("farm", ["readonly_revenue"], indirect=True)
async def test_manual_match_requires_an_explicit_link_and_never_credits_twice(farm):
    await farm.event(False)
    eid = await farm.event()
    rid = await farm.manual()
    with pytest.raises(HTTPException, match="possible_manual_revenue_requires_review"):
        await farm.reconcile(sales=[receipt(eid)])
    link = receipt(eid, manual_revenue_id=rid)
    result = await farm.reconcile(sales=[link])
    assert result["economics"]["gross_margin"] == 900
    assert (await farm.reconcile(sales=[link]))["replayed"]
    assert (
        await farm.db.fetchval(
            "SELECT count(*) FROM farm_revenue_records WHERE season_id=$1", farm.season
        )
        == 1
    )


async def test_distinct_equal_amount_requires_different_evidence(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.reconcile(sales=[receipt(eid)])
    with pytest.raises(HTTPException) as duplicate:
        await farm.manual()
    assert duplicate.value.status_code == 409
    with pytest.raises(HTTPException) as stale:
        await farm.manual(distinct_receipt_line="different", distinct_from_receipt_line="wrong")
    assert stale.value.status_code == 409
    await farm.manual(distinct_receipt_line="different", distinct_from_receipt_line="invoice-A")
    assert (await farm.report())["profitability"]["gross_margin"] == 2100
    with pytest.raises(HTTPException) as again:
        await farm.manual(distinct_receipt_line="different", distinct_from_receipt_line="invoice-A")
    assert again.value.status_code == 409


async def _two_priced_sales(farm):
    """Two sales of 1200, each with its own receipt."""
    first, second = await farm.event(), await farm.event(hour="11")
    return await farm.reconcile(sales=[receipt(first, "invoice-A"), receipt(second, "invoice-B")])


@pytest.mark.parametrize("typed", [2400, 2399.5, 500])
@pytest.mark.parametrize("typed_first", [True, False])
async def test_typed_income_beside_receipts_is_never_added_to_them(farm, typed, typed_first):
    """One typed row may hold the season's total: no single sale has its amount."""
    await farm.event(False)
    if typed_first:
        await farm.manual(amount=typed)
        assert (await farm.report())["profitability"]["gross_margin"] == typed - 300
    economics = (await _two_priced_sales(farm))["economics"]
    if not typed_first:
        assert economics["gross_margin"] == 2100
        await farm.manual(amount=typed)
        economics = (await farm.reconcile())["economics"]
    assert economics["available"] is False and economics["gross_margin"] is None
    assert economics["reason"] == "typed_income_overlap" and economics["note_ar"]
    report = await farm.report()
    assert report["profitability"] is None and report["reason"] == "typed_income_overlap"


async def test_typed_income_with_its_own_receipt_is_added_to_the_sales(farm):
    await farm.event(False)
    await _two_priced_sales(farm)
    await farm.manual(
        amount=500, distinct_receipt_line="straw-1", distinct_from_receipt_line="invoice-A"
    )
    assert (await farm.report())["profitability"]["gross_margin"] == 2600


async def test_typed_income_counts_again_once_every_receipt_is_reversed(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.manual(amount=500)
    await farm.reconcile(sales=[receipt(eid)])
    assert (await farm.report())["reason"] == "typed_income_overlap"
    await farm.reconcile(
        reversals=[dict(custody_event_id=eid, receipt_line="void-A", reason="returned")]
    )
    assert (await farm.report())["profitability"]["gross_margin"] == 200


def own_receipt(revenue_id, ref="straw-1", sale="invoice-A"):
    return dict(revenue_id=revenue_id, receipt_line=ref, distinct_from_receipt_line=sale)


@pytest.mark.parametrize("farm", ["readonly_revenue"], indirect=True)
async def test_income_typed_before_the_sales_can_be_declared_another_sale(farm):
    """Straw typed before the grain receipts would otherwise hide the margin for good."""
    await farm.event(False)
    eid = await farm.event()
    straw = await farm.manual(amount=500, product_name="straw")
    await farm.reconcile(sales=[receipt(eid)])
    (typed,) = (await farm.review())["typed_income"]
    assert (typed["revenue_id"], typed["amount"], typed["product_name"]) == (straw, 500, "straw")
    declared = await farm.reconcile(typed_income=[own_receipt(straw)])
    assert declared["declared_income"] == [straw] and declared["replayed"] is False
    assert declared["economics"]["gross_margin"] == 1400
    assert (await farm.review())["typed_income"] == []
    again = await farm.reconcile(typed_income=[own_receipt(straw)])
    assert again["replayed"] is True and again["declared_income"] == []
    row = await farm.db.fetchrow(
        "SELECT amount,harvest_linked_by,created_by FROM farm_revenue_records WHERE revenue_id=$1",
        straw,
    )
    assert tuple(row) == (500, str(farm.actor.user_id), str(farm.actor.user_id))


async def test_a_sale_and_the_declaration_that_names_it_can_be_sent_together(farm):
    await farm.event(False)
    eid = await farm.event()
    straw = await farm.manual(amount=500)
    both = await farm.reconcile(sales=[receipt(eid)], typed_income=[own_receipt(straw)])
    assert both["economics"]["gross_margin"] == 1400


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"distinct_from_receipt_line": "unknown"}, "posted_sale_receipt_required"),
        ({"revenue_id": "unknown"}, "typed_income_not_found"),
        ({"receipt_line": "invoice-B"}, "harvest_receipt_conflict"),
        ({"revenue_id": "a posted sale"}, "typed_income_not_found"),
        ({"revenue_id": "another season"}, "typed_income_not_found"),
    ],
)
async def test_a_declaration_needs_an_open_typed_row_and_a_posted_sale(farm, change, reason):
    await farm.event(False)
    straw = await farm.manual(amount=500)
    await _two_priced_sales(farm)
    if change.get("revenue_id") == "a posted sale":
        change = {
            "revenue_id": await farm.db.fetchval(
                "SELECT revenue_id FROM farm_revenue_records WHERE harvest_receipt_line='invoice-B'"
            )
        }
    elif change.get("revenue_id") == "another season":
        other = await _type_directly(farm, 500, "YER", season=await _other_season(farm))
        change = {"revenue_id": other}
    with pytest.raises(HTTPException) as refused:
        await farm.reconcile(typed_income=[{**own_receipt(straw), **change}])
    assert (refused.value.status_code, refused.value.detail) == (409, reason)
    assert (await farm.report())["reason"] == "typed_income_overlap"


@pytest.mark.parametrize("blank", ["", "  "])
async def test_the_database_refuses_a_blank_receipt_for_typed_income(farm, blank):
    import asyncpg

    await farm.event(False)
    straw = await farm.manual(amount=500)
    await _two_priced_sales(farm)
    with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
        async with farm.db.transaction():
            await _declare_in_sql(farm, straw, ref=blank)
    with pytest.raises(asyncpg.PostgresError, match="possible_harvest_revenue_requires_review"):
        async with farm.db.transaction():
            await farm.db.execute(
                """INSERT INTO farm_revenue_records(revenue_id,tenant_id,season_id,field_id,
                       revenue_date,amount,currency,source,created_by,harvest_receipt_line,
                       distinct_from_receipt_line)
                   VALUES($1,$2::uuid,$3,$4,$5,700,'YER','manual','owner',$6,'invoice-A')""",
                uuid4().hex,
                farm.actor.tenant_id,
                farm.season,
                farm.field,
                farm.day,
                blank,
            )


@pytest.mark.parametrize("second", [{"revenue_id": "row-1"}, {"receipt_line": "straw-1"}])
async def test_one_request_names_a_typed_row_and_a_receipt_once(second):
    first = {
        "revenue_id": "row-1",
        "receipt_line": "straw-1",
        "distinct_from_receipt_line": "invoice-A",
    }
    other = {**first, "revenue_id": "row-2", "receipt_line": "straw-2"}
    body = {"harvested_area_ha": 2, "lot_ids": ["lot"]}
    hr.HarvestReconciliationRequest(**body, typed_income=[first, other])
    with pytest.raises(ValueError, match="duplicate_sale_or_receipt"):
        hr.HarvestReconciliationRequest(**body, typed_income=[first, {**other, **second}])


async def test_a_declared_row_keeps_its_first_receipt(farm):
    await farm.event(False)
    straw = await farm.manual(amount=500)
    await _two_priced_sales(farm)
    await farm.reconcile(typed_income=[own_receipt(straw)])
    with pytest.raises(HTTPException) as refused:
        await farm.reconcile(typed_income=[own_receipt(straw, ref="straw-2")])
    assert refused.value.status_code == 409


@pytest.mark.parametrize(
    "assignment",
    ["amount=900", "harvest_linked_by=NULL", "distinct_from_receipt_line='unknown'"],
)
async def test_the_database_refuses_a_declaration_that_changes_or_omits_evidence(farm, assignment):
    import asyncpg

    await farm.event(False)
    straw = await farm.manual(amount=500)
    await _two_priced_sales(farm)
    columns = {
        "harvest_receipt_line": "'straw-1'",
        "distinct_from_receipt_line": "'invoice-A'",
        "harvest_linked_by": "'owner'",
    }
    name, value = assignment.split("=")
    columns[name] = value
    sql = ",".join(f"{k}={v}" for k, v in columns.items())
    with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
        async with farm.db.transaction():
            await farm.db.execute(
                f"UPDATE farm_revenue_records SET {sql} WHERE revenue_id=$1", straw
            )


async def test_the_guardrail_facts_never_state_a_doubled_revenue(farm):
    """The finance guardrails read the season and the trailing year from the same rows."""
    from core.farm_operations_ledger import build_governance_farm_context

    async def facts():
        ctx = await build_governance_farm_context(
            farm.db, farm.actor.tenant_id, field_id=farm.field, season_id=farm.season
        )
        return ctx, [ctx.get(f"{scope}_revenue_usd") for scope in ("season", "annual")]

    await farm.event(False)
    first, second = await farm.event(), await farm.event(hour="11")
    typed = {"amount": 2400, "currency": "USD"}
    await farm.manual(**typed)
    assert (await facts())[1] == [2400, 2400]
    sales = [{**receipt(e, ref), "currency": "USD"} for e, ref in ((first, "A"), (second, "B"))]
    await farm.reconcile(sales=sales)
    ctx, stated = await facts()
    assert stated == [None, None]
    for scope in ("season", "annual"):
        assert ctx["unavailable"][f"{scope}_revenue_usd"] == "typed_income_overlap:USD"
        assert ctx[f"{scope}_economics"]["revenue_by_currency"] == {}
        assert ctx[f"{scope}_economics"]["revenue_overlap_currencies"] == ["USD"]


async def _type_directly(farm, amount, currency, *, season=None):
    """A row as an older version stored it: the currency exactly as it was typed."""
    rid = uuid4().hex
    await farm.db.execute(
        """INSERT INTO farm_revenue_records(revenue_id,tenant_id,season_id,field_id,revenue_date,
                                            amount,currency,source,created_by)
           VALUES($1,$2::uuid,$3,$4,$5,$6,$7,'manual','owner')""",
        rid,
        farm.actor.tenant_id,
        season or farm.season,
        farm.field if season is None else None,
        farm.day,
        amount,
        currency,
    )
    return rid


async def _facts(farm):
    from core.farm_operations_ledger import build_governance_farm_context

    ctx = await build_governance_farm_context(
        farm.db, farm.actor.tenant_id, field_id=farm.field, season_id=farm.season
    )
    return ctx["unavailable"], [ctx.get(f"{scope}_revenue_usd") for scope in ("season", "annual")]


#: Every character ``str.strip`` removes, on both sides, and lower case.
_SPACED = ["USD\n", "USD\t", "usd\u00a0", "\u2003USD\r\n", "\x1c\u0085\u3000usd \u202f"]


@pytest.mark.parametrize("currency", _SPACED)
async def test_a_currency_typed_with_any_space_never_doubles_revenue(farm, currency):
    await farm.event(False)
    first, second = await farm.event(), await farm.event(hour="11")
    typed = await _type_directly(farm, 2400, currency)
    assert (await _facts(farm))[1] == [2400, 2400]
    sales = [{**receipt(e, ref), "currency": "USD"} for e, ref in ((first, "A"), (second, "B"))]
    await farm.reconcile(sales=sales)
    reasons, stated = await _facts(farm)
    assert stated == [None, None]
    assert reasons["season_revenue_usd"] == "typed_income_overlap:USD"
    assert (await farm.report("USD"))["reason"] == "typed_income_overlap"
    (listed,) = (await farm.review())["typed_income"]
    assert (listed["revenue_id"], listed["currency"]) == (typed, "USD")
    await farm.reconcile(typed_income=[own_receipt(typed, sale="A")])
    assert (await _facts(farm))[1] == [4800, 4800]


async def test_a_spaced_currency_cannot_hide_an_equal_amount(farm):
    import asyncpg

    await farm.event(False)
    first, second = await farm.event(), await farm.event(hour="11")
    typed = await _type_directly(farm, 1200, "YER\n")
    with pytest.raises(HTTPException, match="possible_manual_revenue_requires_review"):
        await farm.reconcile(sales=[receipt(first)])
    await farm.db.execute("DELETE FROM farm_revenue_records WHERE revenue_id=$1", typed)
    await farm.reconcile(sales=[receipt(first), receipt(second, "invoice-B")])
    with pytest.raises(asyncpg.PostgresError, match="possible_harvest_revenue_requires_review"):
        async with farm.db.transaction():
            await _type_directly(farm, 1200, "yer\u00a0")


async def test_a_cost_with_a_spaced_currency_stays_in_the_margin(farm):
    await farm.db.execute(
        "UPDATE farm_operation_ledger SET currency='YER' || chr(10) WHERE season_id=$1", farm.season
    )
    await farm.manual()
    assert (await farm.report())["profitability"]["gross_margin"] == 900


@pytest.mark.parametrize("typed", _SPACED)
async def test_revenue_is_stored_with_a_plain_currency_code(farm, typed):
    rid = await farm.manual(currency=typed)
    stored = await farm.db.fetchval(
        "SELECT currency FROM farm_revenue_records WHERE revenue_id=$1", rid
    )
    assert stored == "USD"


@pytest.mark.parametrize(
    "currency", ["", " ", "US", "USDT", "U SD", "USD\u200b", "123", "ريال", "ЕВР"]
)
async def test_revenue_without_a_currency_code_is_refused(farm, currency):
    with pytest.raises(ValueError, match="currency_code_required"):
        await farm.manual(currency=currency)


async def _unequal_sales(farm):
    """A of 500 and B of 1200, both with receipts, beside 1200 typed before them."""
    await farm.event(False)
    first, second = await farm.event(), await farm.event(hour="11")
    small = {**receipt(first), "unit_price": "5"}
    return small, receipt(second, "invoice-B")


async def test_income_equal_to_a_sale_must_say_it_is_not_that_sale(farm):
    small, large = await _unequal_sales(farm)
    await farm.reconcile(sales=[small, large])
    pair = {"amount": 1200, "distinct_receipt_line": "straw-1"}
    with pytest.raises(HTTPException) as refused:
        await farm.manual(**pair, distinct_from_receipt_line="invoice-A")
    assert refused.value.status_code == 409
    await farm.manual(**pair, distinct_from_receipt_line="invoice-B")
    assert (await farm.report())["profitability"]["gross_margin"] == 2600


async def _declare_in_sql(farm, revenue_id, *, sale="invoice-A", ref="straw-1"):
    async with farm.db.transaction():
        await farm.db.execute(
            """UPDATE farm_revenue_records SET harvest_receipt_line=$2,
                      distinct_from_receipt_line=$3,harvest_linked_by='owner' WHERE revenue_id=$1""",
            revenue_id,
            ref,
            sale,
        )


async def test_a_declaration_names_the_sale_of_the_same_amount(farm):
    import asyncpg

    small, large = await _unequal_sales(farm)
    await farm.reconcile(sales=[small])
    # Posting an equal sale beside open typed income is refused, so the state is an older one.
    typed = await farm.manual(amount=1200)
    await farm.db.execute("SAVEPOINT equal")
    with pytest.raises(HTTPException, match="possible_manual_revenue_requires_review"):
        await farm.reconcile(sales=[large])
    await farm.db.execute("ROLLBACK TO SAVEPOINT equal")
    from api.routers.farm_operations_ledger import _write_harvest_receipt

    request = hr.HarvestReconciliationRequest(
        harvested_area_ha=2, lot_ids=[farm.lot], sales=[large]
    )
    row = await farm.db.fetchrow(
        """SELECT e.harvest_lot_id,e.quantity_kg,e.occurred_at,l.crop FROM custody_chain_events e
             JOIN harvest_lots l USING(tenant_id,harvest_lot_id) WHERE custody_event_id=$1""",
        large["custody_event_id"],
    )
    scope = (str(farm.actor.tenant_id), farm.field, farm.season)
    assert await _write_harvest_receipt(
        farm.db, scope, "owner", request.sales[0], row, row["quantity_kg"] * 12
    )
    assert (await farm.review())["typed_income"][0]["beside_receipt_line"] == "invoice-B"
    with pytest.raises(HTTPException, match="same_amount_sale_receipt_required"):
        await farm.reconcile(typed_income=[own_receipt(typed, sale="invoice-A")])
    with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
        await _declare_in_sql(farm, typed)
    declared = await farm.reconcile(typed_income=[own_receipt(typed, sale="invoice-B")])
    assert declared["economics"]["gross_margin"] == 2600


async def test_a_reversed_sale_cannot_be_named_in_a_declaration(farm):
    import asyncpg

    await farm.event(False)
    typed = await farm.manual(amount=500)
    await _two_priced_sales(farm)
    eid = await farm.db.fetchval(
        "SELECT custody_event_id FROM farm_revenue_records WHERE harvest_receipt_line='invoice-A'"
    )
    await farm.reconcile(
        reversals=[dict(custody_event_id=eid, receipt_line="void-A", reason="returned")]
    )
    with pytest.raises(HTTPException, match="posted_sale_receipt_required"):
        await farm.reconcile(typed_income=[own_receipt(typed)])
    with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
        await _declare_in_sql(farm, typed)
    await farm.reconcile(typed_income=[own_receipt(typed, sale="invoice-B")])


async def _reverse(farm, *lines):
    for line in lines:
        eid = await farm.db.fetchval(
            "SELECT custody_event_id FROM farm_revenue_records WHERE harvest_receipt_line=$1", line
        )
        await farm.reconcile(
            reversals=[dict(custody_event_id=eid, receipt_line=f"void-{line}", reason="returned")]
        )


@pytest.mark.parametrize("amount", [1200, 700])
async def test_new_income_beside_a_standing_sale_cannot_name_a_reversed_one(farm, amount):
    """Naming the reversed sale says nothing about the one that still stands."""
    await farm.event(False)
    await _two_priced_sales(farm)
    await _reverse(farm, "invoice-A")
    entry = {"amount": amount, "distinct_receipt_line": "straw-1"}
    with pytest.raises(HTTPException) as refused:
        await farm.manual(**entry, distinct_from_receipt_line="invoice-A")
    assert refused.value.status_code == 409
    assert (await farm.report())["profitability"]["gross_margin"] == 900
    await farm.manual(**entry, distinct_from_receipt_line="invoice-B")
    assert (await farm.report())["profitability"]["gross_margin"] == 900 + amount


async def test_a_reversed_sale_of_the_same_amount_does_not_hold_back_new_income(farm):
    """Beside a standing sale of 1200, the reversed sale of 500 asks for nothing."""
    small, large = await _unequal_sales(farm)
    await farm.reconcile(sales=[small, large])
    await _reverse(farm, "invoice-A")
    await farm.manual(
        amount=500, distinct_receipt_line="straw-1", distinct_from_receipt_line="invoice-B"
    )
    assert (await farm.report())["profitability"]["gross_margin"] == 1400


async def test_new_income_can_name_a_reversed_sale_once_none_stands(farm):
    small, large = await _unequal_sales(farm)
    await farm.reconcile(sales=[small, large])
    await _reverse(farm, "invoice-A", "invoice-B")
    entry = {"amount": 1200, "distinct_receipt_line": "straw-1"}
    with pytest.raises(HTTPException):
        await farm.manual(**entry, distinct_from_receipt_line="invoice-A")
    await farm.manual(**entry, distinct_from_receipt_line="invoice-B")
    assert (await farm.report())["profitability"]["gross_margin"] == 900


async def test_a_reversed_sale_is_no_overlap_in_the_facts_or_the_review(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.manual(amount=500, currency="USD")
    await farm.reconcile(sales=[{**receipt(eid), "currency": "USD"}])
    assert (await _facts(farm))[1] == [None, None]
    assert len((await farm.review())["typed_income"]) == 1
    await _reverse(farm, "invoice-A")
    assert (await _facts(farm))[1] == [500, 500]
    assert (await farm.review())["typed_income"] == []


async def _other_season(farm):
    season = uuid4().hex
    await farm.db.execute(
        """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,season_end,status)
           SELECT $1,field_id,tenant_id,'["maize"]',sowing_date - 300,sowing_date - 160,'closed'
             FROM seasons WHERE season_id=$2""",
        season,
        farm.season,
    )
    return season


async def test_the_database_ties_a_declaration_to_one_sale_of_its_season_and_currency(farm):
    import asyncpg

    await farm.event(False)
    dollars = await _type_directly(farm, 500, "USD")
    elsewhere = await _type_directly(farm, 500, "YER", season=await _other_season(farm))
    typed = await farm.manual(amount=500)
    straw = await farm.manual(amount=300)
    await _two_priced_sales(farm)
    for row in (dollars, elsewhere):
        with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
            await _declare_in_sql(farm, row)
    with pytest.raises(HTTPException, match="typed_income_not_found"):
        await farm.reconcile(typed_income=[own_receipt(elsewhere)])
    await _declare_in_sql(farm, typed)
    # A declared row is not a sale, and it is declared once.
    with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
        await _declare_in_sql(farm, straw, sale="straw-1", ref="straw-2")
    with pytest.raises(asyncpg.PostgresError, match="harvest_revenue_immutable"):
        await _declare_in_sql(farm, typed, ref="straw-3")


async def test_other_seasons_and_empty_rows_do_not_hide_revenue(farm):
    """The trailing year holds typed income of one season and receipts of another."""
    await farm.event(False)
    first, second = await farm.event(), await farm.event(hour="11")
    await _type_directly(farm, 700, "USD", season=await _other_season(farm))
    await _type_directly(farm, 0, "USD")
    sales = [{**receipt(e, ref), "currency": "USD"} for e, ref in ((first, "A"), (second, "B"))]
    await farm.reconcile(sales=sales)
    assert (await _facts(farm))[1] == [2400, 3100]
    assert (await farm.review())["typed_income"] == []


async def test_a_declaration_needs_the_farm_ledger(farm, monkeypatch):
    await farm.event(False)
    typed = await farm.manual(amount=500)
    await _two_priced_sales(farm)
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "false")
    with pytest.raises(HTTPException) as off:
        await farm.reconcile(typed_income=[own_receipt(typed)])
    assert (off.value.status_code, off.value.detail) == (404, "farm_operations_ledger_disabled")


async def test_currency_and_book_amounts_are_not_silently_excluded(farm):
    await farm.book(1600, "harvest_sale")
    await farm.book(50, "harvest_sale", "USD")
    await farm.book(9000, "subsidy")
    report = await farm.report("YER")
    assert report["profitability"]["gross_margin"] == 1300
    assert report["excluded_currencies"] == ["USD"]
    assert {
        (r["category"], r["currency"], float(r["amount"])) for r in report["farm_book"]["excluded"]
    } == {("harvest_sale", "USD", 50), ("subsidy", "YER", 9000)}
    await farm.event(False)
    assert (await farm.reconcile())["economics"]["reason"] == "mixed_currency"


async def test_disclose_unrecognized_income_on_reconcile_and_field_state(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.book(9000, "subsidy")
    result = await farm.reconcile(sales=[receipt(eid)])
    economics = result["economics"]
    assert economics["gross_margin"] == 900
    assert float(economics["farm_book"]["excluded"][0]["amount"]) == 9000
    _, state = await harvest_outcomes.read_harvest_context(
        farm.db, farm.actor, farm.field, with_economics=True
    )
    assert state["farm_book"] == economics["farm_book"]


def unassigned(review):
    return [lot["harvest_lot_id"] for lot in review["unassigned_lots"]]


async def test_naming_a_seasonless_lot_in_the_seal_assigns_it(farm):
    """No other route gives an older lot its season; unnamed, it still stops the seal."""
    await farm.event(False)
    for lot in ("older", "stranger"):
        await farm.db.execute(
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
             VALUES($4,$1::uuid,$2,'wheat',$3,1000)""",
            str(farm.actor.tenant_id),
            farm.field,
            farm.day,
            lot,
        )

    async def season_of(lot):
        return await farm.db.fetchval(
            "SELECT season_id FROM harvest_lots WHERE harvest_lot_id=$1", lot
        )

    async def seal(*lots):
        req = hr.HarvestReconciliationRequest(
            harvested_area_ha=2,
            lot_ids=[farm.lot, *lots],
            adoption_digest=(await farm.review())["adoption_digest"],
        )
        return await router.reconcile_field_harvest(farm.field, farm.season, req, user=farm.actor)

    with pytest.raises(HTTPException, match="matching_weighed_harvest_required"):
        await seal("older", "stranger")
    assert await season_of("older") is None  # a refused seal assigns nothing
    body = CustodyEventCreateRequest(
        event_type="harvest", quantity_kg=1000, occurred_at=f"{farm.day}T08:00:00Z"
    )
    await router.add_custody_event("older", body, idem=None, user=farm.actor)
    assert {
        lot["harvest_lot_id"]: lot["weighed"] for lot in (await farm.review())["unassigned_lots"]
    } == {
        "older": True,
        "stranger": False,
    }
    with pytest.raises(HTTPException, match="unassigned_harvest_lots_require_review"):
        await seal("older")
    assert await season_of("older") is None
    await farm.db.execute("DELETE FROM harvest_lots WHERE harvest_lot_id='stranger'")
    # Older rows can name no crop: adoption gives the lot the season's.
    await farm.db.execute("UPDATE harvest_lots SET crop=' ' WHERE harvest_lot_id='older'")
    sealed = await seal("older")
    assert (
        await farm.db.fetchval("SELECT crop FROM harvest_lots WHERE harvest_lot_id='older'")
        == "wheat"
    )
    assert sealed["adopted_lot_ids"] == ["older"] and sealed["quantity_kg"] == 5000
    assert await season_of("older") == farm.season
    again = await seal("older")
    assert again["replayed"] and again["adopted_lot_ids"] == []


async def test_another_farms_manager_cannot_read_the_season_result(farm):
    manager = UserSchema(str(uuid4()), farm.actor.tenant_id, UserRole.MANAGER, "manager")
    manager.farm_scope_loaded, manager.farm_ids_access = True, ["another-farm"]
    with pytest.raises(HTTPException) as refused:
        await ledger.get_season_profitability(farm.season, currency=None, user=manager)
    assert refused.value.status_code == 403


async def test_unassigned_lot_requires_review(farm):
    await farm.event(False)
    await farm.db.execute(
        """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
         VALUES('unknown',$1::uuid,$2,'wheat',$3,100)""",
        str(farm.actor.tenant_id),
        farm.field,
        farm.day,
    )
    assert unassigned(await farm.review()) == ["unknown"]
    with pytest.raises(HTTPException, match="unassigned_harvest_lots_require_review"):
        await farm.reconcile()


async def test_sql_seals_and_farm_grants_are_enforced(farm):
    import asyncpg

    await farm.event(False)
    eid = await farm.event()
    other = UserSchema("other", str(farm.actor.tenant_id), UserRole.MANAGER, "manager")
    other.farm_scope_loaded = True
    other.farm_ids_access = ["elsewhere"]
    with pytest.raises(HTTPException) as exc:
        await farm.reconcile(user=other, sales=[receipt(eid)])
    assert exc.value.status_code == 403 and exc.value.detail == "harvest_farm_not_authorized"
    await farm.reconcile(sales=[receipt(eid)])
    _, refused = await harvest_outcomes.read_harvest_context(
        farm.db, other, farm.field, with_economics=True
    )
    assert refused["available"] is False
    for sql, arg in [
        ("UPDATE seasons SET actual_yield_kg_ha=0 WHERE season_id=$1", farm.season),
        ("UPDATE harvest_lots SET season_id=NULL WHERE harvest_lot_id=$1", farm.lot),
        ("UPDATE farm_revenue_records SET amount=1 WHERE custody_event_id=$1", eid),
        ("DELETE FROM farm_revenue_records WHERE custody_event_id=$1", eid),
        (
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,season_id,crop,
                  harvest_date,quantity_kg)
               SELECT 'late',tenant_id,field_id,season_id,crop,harvest_date,1
                 FROM harvest_lots WHERE harvest_lot_id=$1""",
            farm.lot,
        ),
        (
            """INSERT INTO custody_chain_events(tenant_id,harvest_lot_id,event_type,quantity_kg,
                  occurred_at)
               SELECT tenant_id,harvest_lot_id,'harvest',quantity_kg,now()
                 FROM harvest_lots WHERE harvest_lot_id=$1""",
            farm.lot,
        ),
    ]:
        with pytest.raises(asyncpg.PostgresError) as error:
            async with farm.db.transaction():
                await farm.db.execute(sql, arg)
        assert error.value.sqlstate == "55000"


async def test_reading_the_review_and_a_distinct_receipt_take_a_grant(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.reconcile(sales=[receipt(eid)])
    tenant = str(farm.actor.tenant_id)
    farm_id = await farm.db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", farm.field)
    viewer = UserSchema(str(uuid4()), tenant, UserRole.VIEWER, "viewer")
    viewer.farm_scope_loaded, viewer.farm_ids_access = True, [farm_id]
    with pytest.raises(HTTPException) as refused:
        await hr.read_harvest_review(
            farm.db, user=viewer, field_id=farm.field, season_id=farm.season
        )
    assert refused.value.detail == "harvest_reconciliation_forbidden"
    outsider = UserSchema(str(uuid4()), tenant, UserRole.MANAGER, "manager")
    outsider.farm_scope_loaded, outsider.farm_ids_access = True, ["elsewhere"]
    req = ledger.RevenueRecordIn(
        season_id=farm.season,
        field_id=farm.field,
        revenue_date=farm.day,
        amount=1200,
        distinct_receipt_line="different",
        distinct_from_receipt_line="invoice-A",
    )
    with pytest.raises(HTTPException) as refused:
        await ledger.create_revenue_record(req, user=outsider)
    assert refused.value.status_code == 403


async def test_corrected_currency_and_reversal_targets_are_stable(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.reconcile(sales=[receipt(eid)])
    first = dict(
        custody_event_id=eid,
        receipt_line="void-A",
        reason="wrong currency",
        posted_receipt_line="invoice-A",
    )
    await farm.reconcile(reversals=[first])
    await farm.db.execute(
        "UPDATE farm_operation_ledger SET currency='USD' WHERE season_id=$1", farm.season
    )
    replacement = {
        **receipt(eid, "invoice-B", replaces_receipt_line="invoice-A"),
        "currency": "USD",
    }
    result = await farm.reconcile(sales=[replacement])
    assert result["economics"]["currency"] == "USD" and result["economics"]["sales"] == 1
    assert (await farm.report())["profitability"]["gross_margin"] == 900
    for target in ["invoice-A", None]:
        with pytest.raises(HTTPException, match="reversal_target_changed"):
            await farm.reconcile(
                reversals=[{**first, "receipt_line": "stale", "posted_receipt_line": target}]
            )
    second = {**first, "receipt_line": "void-B", "posted_receipt_line": "invoice-B"}
    assert (await farm.reconcile(reversals=[second]))["reversed_sales"] == [eid]
    assert (await farm.reconcile(reversals=[second]))["replayed"]
    with pytest.raises(HTTPException, match="sale_posting_conflict"):
        await farm.reconcile(sales=[replacement])


async def test_missing_or_unmatched_manual_evidence_cannot_be_attached(farm):
    await farm.event(False)
    eid = await farm.event()
    rid = await farm.manual()
    for bad in [
        {"manual_revenue_id": "not-in-scope"},
        {"manual_revenue_id": rid, "unit_price": "100"},
    ]:
        with pytest.raises(HTTPException) as exc:
            await farm.reconcile(sales=[{**receipt(eid), **bad}])
        assert exc.value.status_code == 409
    assert (
        await farm.db.fetchval(
            "SELECT custody_event_id FROM farm_revenue_records WHERE revenue_id=$1", rid
        )
        is None
    )
    assert not (await farm.review())["sealed"]


async def test_new_unassigned_lot_cannot_bypass_sealed_set(farm):
    import asyncpg

    await farm.event(False)
    await farm.reconcile()
    with pytest.raises(asyncpg.PostgresError) as error:
        async with farm.db.transaction():
            await farm.db.execute(
                """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
              VALUES($1,$2::uuid,$3,'wheat',$4,100)""",
                uuid4().hex,
                str(farm.actor.tenant_id),
                farm.field,
                farm.day,
            )
    assert error.value.sqlstate == "55000"


async def test_field_worker_sees_harvest_not_farm_economics(farm, monkeypatch):
    await farm.event(False)
    await farm.reconcile()
    worker = UserSchema("worker", str(farm.actor.tenant_id), UserRole.WORKER, "worker")
    worker.farm_scope_loaded = True
    worker.farm_ids_access = [
        await farm.db.fetchval("SELECT farm_id FROM fields WHERE field_id=$1", farm.field)
    ]
    spy = AsyncMock(wraps=hr.read_harvest_economics)
    monkeypatch.setattr(hr, "read_harvest_economics", spy)
    harvest, money = await harvest_outcomes.read_harvest_context(
        farm.db, worker, farm.field, with_economics=True
    )
    assert harvest["available"] and not money["available"]
    spy.assert_not_awaited()


async def test_listing_rejects_oversale_and_keeps_partial_balance(farm):
    await farm.event(False)
    listing = await farm.db.fetchval(
        """INSERT INTO market_sales_listings(tenant_id,crop_type,quantity_kg,price_per_kg_usd,harvest_lot_id)
                   VALUES($1::uuid,'wheat',600,50,$2) RETURNING listing_id""",
        str(farm.actor.tenant_id),
        farm.lot,
    )

    async def sell(kg):
        request = CustodyEventCreateRequest(
            event_type="sales",
            quantity_kg=kg,
            occurred_at=f"{farm.day}T12:00:00Z",
            event_details={"listing_id": str(listing)},
        )
        return await router.add_custody_event(farm.lot, request, idem=None, user=farm.actor)

    with pytest.raises(HTTPException) as denied:
        await sell(601)
    assert denied.value.status_code == 409
    assert (await sell(100))["custody_event_id"] == (await sell(100))["custody_event_id"]
    assert (
        await farm.db.fetchval(
            "SELECT quantity_kg FROM market_sales_listings WHERE listing_id=$1", listing
        )
        == 500
    )
    assert (
        await farm.db.fetchval("SELECT status FROM harvest_lots WHERE harvest_lot_id=$1", farm.lot)
        == "harvested"
    )


@pytest.mark.parametrize("source", ["manual", "book"])
async def test_local_revenue_and_costs_use_one_farm_day(farm, source, monkeypatch):
    from api import farm_ledger_amounts

    await farm.db.execute(
        """UPDATE farms SET timezone='Asia/Aden' WHERE farm_id=(
             SELECT farm_id FROM fields WHERE field_id=$1)""",
        farm.field,
    )
    if source == "manual":
        await farm.manual()
    else:
        await farm.book(1200, "harvest_sale")
    await farm.db.execute(
        """INSERT INTO farm_operation_ledger(operation_id,tenant_id,season_id,farm_id,field_id,operation_type,operation_date,cost_amount,currency)
        SELECT $1,tenant_id,season_id,farm_id,field_id,operation_type,operation_date+1,500,'YER'
          FROM farm_operation_ledger WHERE season_id=$2""",
        uuid4().hex,
        farm.season,
    )
    instant = datetime.combine(farm.day, datetime.min.time(), UTC) - timedelta(hours=3, minutes=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(farm_ledger_amounts, "datetime", Clock)
    assert (await farm.report())["reason"] == "unverified_income"
    instant += timedelta(minutes=2)
    assert (await farm.report())["profitability"]["gross_margin"] == 900
    instant += timedelta(days=1)
    assert (await farm.report())["profitability"]["gross_margin"] == 400


async def test_refund_is_visible_without_losing_other_active_income(farm):
    await farm.event(False)
    eid = await farm.event()
    await farm.reconcile(sales=[receipt(eid)])
    await farm.manual(distinct_receipt_line="independent", distinct_from_receipt_line="invoice-A")
    refund = dict(custody_event_id=eid, receipt_line="refund-A", reason="seller refund")
    result = await farm.reconcile(reversals=[refund])
    assert result["economics"]["reversed"] == 1 and result["economics"]["gross_margin"] == 900
    assert (await farm.report())["reversed_custody"] is True
    await farm.reconcile(sales=[receipt(eid, "invoice-B", replaces_receipt_line="invoice-A")])
    report = await farm.report()
    assert report["reversed_custody"] is False
    assert report["profitability"]["gross_margin"] == 2100


@pytest.mark.parametrize("hour", ["20", "22"])
async def test_manual_link_requires_exact_utc_or_farm_sale_date(farm, hour):
    await farm.db.execute(
        """UPDATE farms SET timezone='Asia/Aden' WHERE farm_id=(
             SELECT farm_id FROM fields WHERE field_id=$1)""",
        farm.field,
    )
    await farm.event(False)
    eid = await farm.event(hour=hour)
    rid = await farm.manual(revenue_date=farm.day + timedelta(days=1))
    sale = receipt(eid, manual_revenue_id=rid)
    if hour == "20":
        with pytest.raises(HTTPException) as exc:
            await farm.reconcile(sales=[sale])
        assert exc.value.status_code == 409
    else:
        result = await farm.reconcile(sales=[sale])
        assert result["economics"]["gross_margin"] == 900
        assert (await farm.reconcile(sales=[sale]))["replayed"]


@pytest.mark.parametrize("explicit_end", [True, False])
async def test_open_end_yields_to_next_same_crop_sowing_only(farm, explicit_end):
    import asyncpg

    new_day = farm.day + timedelta(days=2)
    await farm.db.execute(
        "UPDATE seasons SET season_end=$2 WHERE season_id=$1",
        farm.season,
        new_day if explicit_end else None,
    )
    await farm.event(False)
    await farm.reconcile()
    tenant = str(farm.actor.tenant_id)
    for crop, day in [("barley", farm.day + timedelta(days=1)), ("wheat", new_day)]:
        await farm.db.execute(
            """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,status)
            VALUES($1,$2,$3::uuid,jsonb_build_array($4::text),$5,'closed')""",
            crop,
            farm.field,
            tenant,
            crop,
            day,
        )

    async def insert(day):
        await farm.db.execute(
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
            VALUES($1,$2::uuid,$3,'wheat',$4,100)""",
            uuid4().hex,
            tenant,
            farm.field,
            day,
        )

    with pytest.raises(asyncpg.PostgresError, match="harvest_season_unavailable_or_sealed"):
        async with farm.db.transaction():
            await insert(new_day - timedelta(days=1))
    if explicit_end:
        with pytest.raises(asyncpg.PostgresError, match="harvest_season_unavailable_or_sealed"):
            async with farm.db.transaction():
                await insert(new_day)
    else:
        await insert(new_day)
        assert not unassigned(await farm.review())
        newest = await hr.read_harvest_review(
            farm.db, user=farm.actor, field_id=farm.field, season_id="wheat"
        )
        assert len(newest["unassigned_lots"]) == 1


async def test_planned_sowing_cannot_hide_existing_unassigned_mass(farm):
    await farm.db.execute("UPDATE seasons SET season_end=NULL WHERE season_id=$1", farm.season)
    await farm.event(False)
    await farm.db.execute(
        """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,status)
        VALUES($1,$2,$3::uuid,'["wheat"]',$4,'planned')""",
        uuid4().hex,
        farm.field,
        str(farm.actor.tenant_id),
        farm.day - timedelta(days=1),
    )
    await farm.db.execute(
        """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
        VALUES('extra',$1::uuid,$2,'wheat',$3,250)""",
        str(farm.actor.tenant_id),
        farm.field,
        farm.day,
    )
    assert unassigned(await farm.review()) == ["extra"]
    with pytest.raises(HTTPException, match="unassigned_harvest_lots_require_review"):
        await farm.reconcile()


async def _candidate(farm, crop, *, lid="hl-untagged", weighed=True):
    await farm.db.execute(
        """INSERT INTO harvest_lots
        (harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
        VALUES($1,$2::uuid,$3,$4,$5,1000)""",
        lid,
        str(farm.actor.tenant_id),
        farm.field,
        crop,
        farm.day,
    )
    if weighed:
        body = CustodyEventCreateRequest(
            event_type="harvest", quantity_kg=1000, occurred_at=f"{farm.day}T08:30:00Z"
        )
        await router.add_custody_event(lid, body, idem=None, user=farm.actor)


@pytest.mark.parametrize("crop", [None, "", "   ", "wheat"])
async def test_named_lot_seal_http(farm, crop):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    await farm.event(False)
    await _candidate(farm, crop)
    app = FastAPI()
    app.include_router(router.router)
    for route in router.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name in ("user", "_field_actor", "_outcome_actor", "_analytics_actor"):
                app.dependency_overrides[dep.call] = lambda: farm.actor
    path = f"/api/v1/fields/{farm.field}/seasons/{farm.season}/harvest-reconciliation"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = (
            await client.get(
                "/api/v1/harvest-lots",
                params={"field_id": farm.field, "season_id": farm.season, "review": "true"},
            )
        ).json()
        assert unassigned(before) == ["hl-untagged"]
        (pending,) = before["unassigned_lots"]
        assert pending["crop"] == crop and pending["weighed"]
        assert pending["harvest_events"] == 1 and pending["quantity_kg"] == 1000
        body = {
            "harvested_area_ha": "2",
            "lot_ids": [farm.lot, "hl-untagged"],
            "adoption_digest": before["adoption_digest"],
        }
        first = await client.post(path, json=body)
        assert first.status_code == 200, first.text
        sealed = first.json()
        assert sealed["quantity_kg"] == 5000 and sealed["actual_yield_t_ha"] == 2.5
        after = (
            await client.get(
                "/api/v1/harvest-lots",
                params={"field_id": farm.field, "season_id": farm.season, "review": "true"},
            )
        ).json()
        assert after["sealed"] and after["unassigned_lots"] == []
        assert len(after["lots"]) == 2 and all(lot["crop"] == "wheat" for lot in after["lots"])
        again = (await client.post(path, json=body)).json()
        assert again["replayed"] and again["harvest_digest"] == sealed["harvest_digest"]
        assert (await client.post(path, json={**body, "lot_ids": [farm.lot]})).status_code == 409
        assert (await client.post(path, json={**body, "harvested_area_ha": "1"})).status_code == 409


@pytest.mark.parametrize(
    "case,reason",
    [
        ("missing_weight", "matching_weighed_harvest_required"),
        ("not_all_named", "unassigned_harvest_lots_require_review"),
        ("foreign_id", "harvest_lot_set_changed"),
        ("different_crop", "harvest_lot_set_changed"),
        ("area", "harvest_area_exceeds_field"),
        ("several_crops", "single_crop_required"),
        ("with_receipt", "adoption_requires_separate_seal"),
        ("with_typed_income", "adoption_requires_separate_seal"),
        ("assigned_unknown", "lot_crop_or_mass_mismatch"),
        ("other_farm", "harvest_farm_not_authorized"),
    ],
)
async def test_named_lot_failure_is_atomic(farm, case, reason):
    await farm.event(False)
    crop = "barley" if case == "different_crop" else None
    await _candidate(farm, crop, weighed=case != "missing_weight")
    lots = [farm.lot, "hl-untagged"]
    actor = farm.actor
    if case == "not_all_named":
        await _candidate(farm, "wheat", lid="also-pending")
    if case == "foreign_id":
        lots.append("not-in-review")
    if case == "assigned_unknown":
        await farm.db.execute("UPDATE harvest_lots SET crop=NULL WHERE harvest_lot_id=$1", farm.lot)
    if case == "several_crops":
        await farm.db.execute(
            """UPDATE seasons SET crops='["wheat","barley"]' WHERE season_id=$1""", farm.season
        )
    if case == "other_farm":
        actor = UserSchema("other", str(farm.actor.tenant_id), UserRole.MANAGER, "manager")
        actor.farm_scope_loaded, actor.farm_ids_access = True, ["different"]
    req = hr.HarvestReconciliationRequest(
        harvested_area_ha=3 if case == "area" else 2,
        lot_ids=lots,
        adoption_digest=(await farm.review())["adoption_digest"],
        sales=[receipt(await farm.event())] if case == "with_receipt" else [],
        typed_income=[{"revenue_id": "r", "receipt_line": "a", "distinct_from_receipt_line": "b"}]
        if case == "with_typed_income"
        else [],
    )
    with pytest.raises(HTTPException) as denied:
        await router.reconcile_field_harvest(farm.field, farm.season, req, user=actor)
    assert denied.value.detail == reason
    assert denied.value.status_code == (403 if case == "other_farm" else 409)
    row = await farm.db.fetchrow(
        "SELECT season_id, crop FROM harvest_lots WHERE harvest_lot_id='hl-untagged'"
    )
    assert tuple(row) == (None, crop)
    assert not (await farm.review())["sealed"]
    assert not await farm.db.fetchval(
        "SELECT count(*) FROM farm_revenue_records WHERE season_id=$1", farm.season
    )


@pytest.mark.parametrize(
    "change", ["crop", "farm", "area", "season", "missing", "stale", "assigned"]
)
async def test_named_lot_rejects_stale_review_before_sealing(farm, change):
    # With no assigned crop there is no other row to catch a changed season.
    await farm.db.execute("DELETE FROM harvest_lots WHERE harvest_lot_id=$1", farm.lot)
    await _candidate(farm, None)
    preview = await farm.review()
    assert not preview["lots"] and unassigned(preview) == ["hl-untagged"]
    body = dict(harvested_area_ha="2", lot_ids=["hl-untagged"])
    if change != "missing" and preview.get("adoption_digest"):
        body["adoption_digest"] = "0" * 64 if change == "stale" else preview["adoption_digest"]
    if change == "crop":
        await farm.db.execute(
            """UPDATE seasons SET crops='["barley"]' WHERE season_id=$1""", farm.season
        )
    if change == "area":
        await farm.db.execute("UPDATE fields SET area_ha=3 WHERE field_id=$1", farm.field)
    if change == "season":  # a column the review does not name one by one
        await farm.db.execute("UPDATE seasons SET cultivar='x' WHERE season_id=$1", farm.season)
    if change == "farm":
        new_farm = uuid4().hex
        await farm.db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'new')",
            new_farm,
            str(farm.actor.tenant_id),
        )
        await farm.db.execute(
            "UPDATE fields SET farm_id=$1 WHERE field_id=$2", new_farm, farm.field
        )
    if change == "assigned":
        await farm.db.execute(
            "UPDATE harvest_lots SET season_id=$1, crop='wheat' WHERE harvest_lot_id='hl-untagged'",
            farm.season,
        )
    req = hr.HarvestReconciliationRequest(**body)
    with pytest.raises(HTTPException) as error:
        await router.reconcile_field_harvest(farm.field, farm.season, req, user=farm.actor)
    assert (
        error.value.status_code == 409 and error.value.detail == "harvest_adoption_review_changed"
    )
    assert not (await farm.review())["sealed"]
    row = await farm.db.fetchrow(
        "SELECT season_id, crop FROM harvest_lots WHERE harvest_lot_id='hl-untagged'"
    )
    assert tuple(row) == ((farm.season, "wheat") if change == "assigned" else (None, None))


@pytest.mark.parametrize("change", ["pending_lot", "assigned_lot", "pending_sale"])
async def test_named_lot_rejects_a_review_older_than_the_lots(farm, change):
    await farm.event(False)
    await _candidate(farm, None)
    digest = (await farm.review())["adoption_digest"]
    if change == "pending_lot":
        await farm.db.execute(
            "UPDATE harvest_lots SET crop='wheat' WHERE harvest_lot_id='hl-untagged'"
        )
    if change == "assigned_lot":
        await farm.db.execute(
            "UPDATE harvest_lots SET status='stored' WHERE harvest_lot_id=$1", farm.lot
        )
    if change == "pending_sale":
        body = CustodyEventCreateRequest(
            event_type="sales", quantity_kg=100, occurred_at=f"{farm.day}T09:30:00Z"
        )
        await router.add_custody_event("hl-untagged", body, idem=None, user=farm.actor)
    req = hr.HarvestReconciliationRequest(
        harvested_area_ha=2, lot_ids=[farm.lot, "hl-untagged"], adoption_digest=digest
    )
    with pytest.raises(HTTPException) as denied:
        await router.reconcile_field_harvest(farm.field, farm.season, req, user=farm.actor)
    assert (denied.value.status_code, denied.value.detail) == (
        409,
        "harvest_adoption_review_changed",
    )
    assert not (await farm.review())["sealed"]


async def test_yield_is_per_harvested_hectare_not_per_field_hectare(farm):
    await farm.event(False)
    await farm.db.execute("UPDATE fields SET area_ha=5 WHERE field_id=$1", farm.field)
    req = hr.HarvestReconciliationRequest(harvested_area_ha=2, lot_ids=[farm.lot])
    sealed = await router.reconcile_field_harvest(farm.field, farm.season, req, user=farm.actor)
    assert (sealed["quantity_kg"], sealed["harvested_area_ha"]) == (4000, 2)
    assert (sealed["actual_yield_t_ha"], sealed["actual_yield_kg_ha"]) == (2, 2000)


async def _commercial(farm, kind, *, actor=None, key=None, **data):
    req = ledger.CommercialCommand(
        farm_id=farm.farm_id,
        commercial=dict(kind=kind, evidence_ref=uuid4().hex, **data),
    )
    return await ledger.create_operation_ledger_record(
        req, user=actor or farm.actor, idem=key or str(uuid4())
    )


async def _membership(farm, **overrides):
    args = dict(
        farmer_id=farm.actor.user_id,
        cooperative_id="coop1",
        valid_from=farm.day,
        valid_until=farm.day + timedelta(days=30),
    )
    result = await _commercial(farm, "membership", **(args | overrides))
    return result["commercial_id"]


async def _supply(farm):
    result = await _commercial(
        farm,
        "supply",
        membership_id=await _membership(farm),
        crop="wheat",
        factory_id="mill",
        valid_from=farm.day,
        valid_until=farm.day + timedelta(days=20),
    )
    return result["commercial_id"]


async def test_private_referral_is_subject_bound_revocable_and_local_only(farm):
    from api.farm_ledger_amounts import read_commercial

    actor = farm.actor
    other = UserSchema(str(uuid4()), actor.tenant_id, UserRole.OWNER, "other")
    membership_id = await _membership(farm)
    end = farm.day + timedelta(days=10)
    data = dict(
        membership_id=membership_id,
        provider_id="provider1",
        purpose="inputs",
        valid_until=end,
        consent=True,
    )
    with pytest.raises(HTTPException, match="farmer_only"):
        await _commercial(farm, "finance_referral", actor=other, **data)
    with pytest.raises(HTTPException, match="outside_commercial_term"):
        await _commercial(farm, "finance_referral", **(data | {"valid_until": farm.day}))
    req = ledger.CommercialCommand(
        farm_id=farm.farm_id,
        commercial={
            "kind": "finance_referral",
            "evidence_ref": "consent-1",
            **data,
        },
    )
    key = str(uuid4())
    receipt = await ledger.create_operation_ledger_record(req, user=actor, idem=key)
    assert receipt == await ledger.create_operation_ledger_record(req, user=actor, idem=key)
    assert receipt["external_delivery"] is receipt["credit_scoring"] is False
    assert "provider1" not in str(receipt)

    async def lookup(user):
        async with ledger.tenant_connection(user) as conn:
            return await read_commercial(conn, user, farm.farm_id, key)

    assert (await lookup(actor))["active"]
    with pytest.raises(HTTPException, match="commercial_record_not_found"):
        await lookup(other)
    with pytest.raises(HTTPException):
        await _commercial(farm, "withdraw_referral", actor=other, referral_id=key)
    await _commercial(farm, "withdraw_referral", referral_id=key)
    record = await lookup(actor)
    assert record["withdrawn"] and not record["active"]
    with pytest.raises(HTTPException, match="duplicate_commercial_record"):
        await _commercial(farm, "withdraw_referral", referral_id=key)


async def test_supply_terms_farm_and_tenant_are_bound_to_approved_membership(farm):
    membership = await _membership(farm)
    data = dict(
        membership_id=membership,
        crop="wheat",
        factory_id="mill",
        valid_from=farm.day,
        valid_until=farm.day + timedelta(days=31),
    )
    with pytest.raises(HTTPException, match="outside_commercial_term"):
        await _commercial(farm, "supply", **data)
    other = UserSchema(str(uuid4()), farm.actor.tenant_id, UserRole.MANAGER, "other")
    with pytest.raises(HTTPException, match="commercial_owner_required"):
        await _commercial(farm, "supply", actor=other, **data)
    with pytest.raises(HTTPException, match="commercial_farm_access_denied"):
        await _commercial(
            farm,
            "finance_referral",
            actor=other,
            membership_id=membership,
            provider_id="p",
            purpose="equipment",
            consent=True,
            valid_until=farm.day,
        )
    alien = UserSchema(str(uuid4()), str(uuid4()), UserRole.OWNER, "alien")
    async with ledger.tenant_connection(alien) as conn:
        assert not await conn.fetchval(
            "SELECT count(*) FROM farm_commercial_records WHERE record_id=$1", membership
        )


def _weighing(farm):
    return CustodyEventCreateRequest(
        event_type="harvest",
        quantity_kg=4000,
        occurred_at=f"{farm.day}T08:00:00Z",
        event_details={
            "scale_ticket": {
                "scale_id": "scale1",
                "ticket_id": "ticket-123",
                "calibrated_at": f"{farm.day}T07:00:00Z",
                "calibration_ref": "cert-2",
                "calibration_valid_until": f"{farm.day}T09:00:00Z",
                "net_kg": 4000,
                "source": "scale_export",
                "evidence_ref": "reading-123",
            }
        },
    )


async def test_missing_ticket_registry_or_unconfirmed_owner_write_leaves_no_receipt(
    farm, monkeypatch
):
    # Simulate an older registry and a lost owner acknowledgement without changing the schema.
    class MissingProof(LiveConnection):
        async def fetchval(self, query, *args, **kwargs):
            if "to_regclass('uq_harvest_scale_ticket')" in query:
                return False
            value = await farm.db.fetchval(query, *args, **kwargs)
            if "public.field_record_commercial(" in query:
                return None
            return value

    with monkeypatch.context() as patch:
        patch.setattr(ledger.platform_runtime, "_DB_POOL", LiveConnection(MissingProof(farm.db)))
        with pytest.raises(HTTPException, match="scale_ticket_registry_unavailable") as error:
            await router.add_custody_event(farm.lot, _weighing(farm), idem=None, user=farm.actor)
        assert error.value.status_code == 503
        with pytest.raises(HTTPException, match="commercial_write_unconfirmed") as error:
            await _membership(farm)
        assert error.value.status_code == 503
    assert not await farm.db.fetchval(
        "SELECT 1 FROM farm_commercial_records WHERE farm_id=$1", farm.farm_id
    )
    assert not await farm.db.fetchval(
        "SELECT 1 FROM custody_chain_events WHERE harvest_lot_id=$1", farm.lot
    )
    assert await _membership(farm)


async def test_scale_ticket_bound_to_seal_cannot_be_used_on_another_lot(farm):
    request = _weighing(farm)
    one = await router.add_custody_event(farm.lot, request, idem=None, user=farm.actor)
    assert one == await router.add_custody_event(farm.lot, request, idem=None, user=farm.actor)
    sealed = await farm.reconcile(require_scale_tickets=True)
    proof = sealed["weighing_provenance"][farm.lot]
    assert proof["source"] == "reported_scale_ticket" and not proof["device_verified"]
    assert proof["ticket"]["ticket_id"] == "ticket-123"
    assert (await farm.review())["lots"][0]["weighing_provenance"] == proof
    await farm.db.execute(
        """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,crop,harvest_date,quantity_kg)
           VALUES('different',$1::uuid,$2,'corn',$3,4000)""",
        farm.actor.tenant_id,
        farm.field,
        farm.day,
    )
    with pytest.raises(HTTPException, match="duplicate_scale_ticket"):
        await router.add_custody_event("different", request, idem=None, user=farm.actor)


async def test_manual_scale_legacy_can_never_claim_ticket(farm):
    await farm.event(False)
    with pytest.raises(HTTPException, match="scale_ticket_required"):
        await farm.reconcile(require_scale_tickets=True)
    sealed = await farm.reconcile()
    assert sealed["weighing_provenance"][farm.lot] == {"source": "manual", "device_verified": False}


def _batch(farm, supply, amount=3000, **changes):
    details = dict(
        batch_id="manufacture1",
        supply_id=supply,
        factory_id="mill",
        input_kg=amount,
        output_batch_id="flour1",
        product="flour",
        output_kg=amount - 20,
        waste_kg=20,
        evidence_ref="batch-book",
    )
    return CustodyEventCreateRequest(
        event_type="manufacturing",
        quantity_kg=amount,
        occurred_at=f"{farm.day}T10:00:00Z",
        event_details=details | changes,
    )


async def test_manufacturing_requires_inventory_permission_and_a_new_output_identity(farm):
    await farm.event(False)
    supply = await _supply(farm)
    await farm.reconcile()
    batch = _batch(farm, supply)
    worker = UserSchema(str(uuid4()), farm.actor.tenant_id, UserRole.WORKER, "worker")
    async with ledger.tenant_connection(worker) as conn:
        with pytest.raises(HTTPException, match="manufacturing_not_authorized") as error:
            await hr.check_manufacturing_supply(
                conn,
                worker,
                farm.lot,
                batch.event_details,
                datetime.fromisoformat(batch.occurred_at),
            )
        assert error.value.status_code == 403
    same_lot = _batch(farm, supply, output_batch_id=farm.lot.upper())
    with pytest.raises(HTTPException, match="distinct_output_batch_required") as error:
        await router.add_custody_event(farm.lot, same_lot, idem=None, user=farm.actor)
    assert error.value.status_code == 422
    assert not await farm.db.fetchval(
        "SELECT 1 FROM custody_chain_events WHERE harvest_lot_id=$1 AND event_type='manufacturing'",
        farm.lot,
    )


async def test_fully_processed_lot_cannot_be_listed_for_sale(farm, monkeypatch):
    monkeypatch.setattr(router, "verify_platform_internal_tenant", lambda *_: None)
    await farm.event(False)
    supply = await _supply(farm)
    await farm.reconcile()
    await router.add_custody_event(farm.lot, _batch(farm, supply, 4000), idem=None, user=farm.actor)
    offer = router.MarketListingCreateRequest(
        tenant_id=farm.actor.tenant_id,
        harvest_lot_id=farm.lot,
        quantity_kg=1,
        crop_type="wheat",
        price_per_kg_usd=1,
    )
    with pytest.raises(HTTPException, match="processed") as denied:
        await router.internal_create_market_listing(offer, None)
    assert denied.value.status_code == 409


async def test_brand_entitlement_and_manufacturing_share_sale_reservations(farm, monkeypatch):
    monkeypatch.setattr(router, "verify_platform_internal_tenant", lambda *_: None)
    await farm.event(False)
    supply = await _supply(farm)
    end = farm.day + timedelta(days=15)
    brand = dict(
        brand_id="b1",
        brand_owner="cooperative",
        brand_name="Wheat collective",
        harvest_lot_id=farm.lot,
        supply_id=supply,
        valid_from=farm.day,
        valid_until=end,
    )
    with pytest.raises(HTTPException, match="brand_requires_sealed_supply_lot"):
        await _commercial(farm, "brand_entitlement", **brand)
    sealed = await farm.reconcile()
    grant = await _commercial(farm, "brand_entitlement", **brand)
    with pytest.raises(HTTPException, match="brand_identity_conflict"):
        await _commercial(farm, "brand_entitlement", **(brand | {"brand_owner": "factory"}))

    async def offer(**changes):
        args = dict(
            tenant_id=farm.actor.tenant_id,
            harvest_lot_id=farm.lot,
            brand_entitlement_id=grant["commercial_id"],
            quantity_kg=1000,
            crop_type="wheat",
            price_per_kg_usd=1,
        )
        return await router.internal_create_market_listing(
            router.MarketListingCreateRequest(**(args | changes)), None
        )

    for change in (
        {"available_until": str(end + timedelta(days=1))},
        {"crop_type": "corn"},
        {"brand_entitlement_id": supply},
    ):
        with pytest.raises(HTTPException, match="brand_entitlement_not_valid_for_lot"):
            await offer(**change)
    for invalid in ({"batch_id": "other"}, {"harvest_lot_id": None}):
        with pytest.raises(ValueError, match="brand_requires_single_harvest_lot"):
            await offer(**invalid)
    sale = await offer()
    assert sale["brand_owner_id"] == "coop1" and sale["brand_id"] == "b1"
    assert sale["available_until"] == str(end)

    async def process(amount=3000, **changes):
        return await router.add_custody_event(
            farm.lot, _batch(farm, supply, amount, **changes), idem=None, user=farm.actor
        )

    with pytest.raises(HTTPException, match="manufacturing_requires_sealed_supply_lot"):
        await process(factory_id="other")
    with pytest.raises(HTTPException, match="محجوزة"):
        await process(3100)
    batch = await process(2000)
    assert batch == await process(2000)
    with pytest.raises(HTTPException, match="duplicate_manufacturing_batch"):
        await process(1000)
    await process(1000, batch_id="manufacture2", output_batch_id="flour2")
    with pytest.raises(HTTPException) as err:
        await offer(quantity_kg=1)
    assert err.value.status_code == 409
    revisited = await farm.reconcile()
    assert revisited["harvest_digest"] == sealed["harvest_digest"]
    assert revisited["sold_quantity_kg"] == 0 and revisited["manufacturing_input_kg"] == 3000
    with pytest.raises(HTTPException, match="sale_outside_verified_harvest"):
        await farm.reconcile(sales=[receipt(batch["custody_event_id"])])


async def test_commercial_role_boundary_rejects_direct_and_foreign_commands(farm):
    import json

    import asyncpg
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from shared.owner_calls import platform_caller

    tenant = farm.actor.tenant_id
    actor = farm.actor.user_id
    payload = json.dumps(
        {
            "kind": "membership",
            "evidence_ref": "abc",
            "farmer_id": actor,
            "cooperative_id": "coop",
            "valid_from": "2025-01-01",
            "valid_until": "2026-01-01",
        }
    )
    async with ledger.tenant_connection(farm.actor) as db:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with db.transaction():
                await db.execute(
                    """INSERT INTO farm_commercial_records
                       (tenant_id,farm_id,record_id,actor_id,kind,valid_from,valid_until,payload)
                       VALUES ($1,$2,$3,$4,'membership','2025-01-01','2026-01-01',$5::jsonb)""",
                    tenant,
                    farm.farm_id,
                    uuid4(),
                    actor,
                    payload,
                )
        routine = "SELECT public.field_record_commercial($1::uuid,$2::text,$3::uuid,$4::jsonb)"
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with db.transaction():
                await db.fetchval(routine, tenant, farm.farm_id, uuid4(), payload)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with platform_caller(db, tenant):
                await db.fetchval(routine, uuid4(), farm.farm_id, uuid4(), payload)
        assert not await db.fetchval("SELECT 1 FROM farm_commercial_records")
    app = FastAPI()
    app.include_router(ledger.router)
    for route in ledger.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: farm.actor
    path = "/api/v1/farm-ledger/operations"
    key = str(uuid4())
    body = {"farm_id": farm.farm_id, "commercial": json.loads(payload)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, json=body)).status_code == 428
        mixed = {**body, "operation_type": "harvest", "operation_date": "2025-03-01"}
        assert (await client.post(path, json=mixed)).status_code == 422
        bad_date = {**body, "commercial": {**body["commercial"], "valid_from": 0}}
        assert (await client.post(path, json=bad_date)).status_code == 422
        reversed_term = {**body, "commercial": {**body["commercial"], "valid_until": "2024-12-31"}}
        invalid = await client.post(path, json=reversed_term)
        assert invalid.status_code == 422 and "invalid_commercial_term" in invalid.text
        created = await client.post(path, json=body, headers={"Idempotency-Key": key})
        assert created.status_code == 201 and created.json()["commercial_id"] == key
        response = await client.get(path, params={"commercial_id": key, "farm_id": farm.farm_id})
        assert response.status_code == 200 and response.json()["commercial"] == body["commercial"]
        filters = {"commercial_id": key, "farm_id": farm.farm_id, "field_id": farm.field}
        mixed = await client.get(path, params=filters)
        assert mixed.status_code == 422 and mixed.json()["detail"] == "mixed_commercial_filters"
        absent = await client.get(path, params={"commercial_id": key, "farm_id": uuid4().hex})
        assert absent.status_code == 404 and absent.json()["detail"] == "commercial_farm_not_found"
        farm.actor.role = UserRole.WORKER
        denied = await client.get(path, params={"commercial_id": key, "farm_id": farm.farm_id})
        assert denied.status_code in {403, 404}
