"""Weighed field-season closure and receipt-based custody sales."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from api.harvest_models import (
    HarvestReconciliationRequest,
    measure_harvest,
    read_harvest_economics,
    reconcile_harvest,
)
from core.canonical_schemas import UserRole, UserSchema
from core.engines.harvest_traceability import custody_event_hash_of
from fastapi import HTTPException
from pydantic import ValidationError

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
SEASON = {
    "field_id": "f1",
    "season_id": "s1",
    "farm_id": "farm1",
    "area_ha": 2,
    "crops": '["wheat"]',
    "sowing_date": date(2026, 1, 1),
    "status": "active",
    "harvest_digest": None,
    "actual_yield_kg_ha": None,
}
LOTS = [
    dict(harvest_lot_id=lot, crop="wheat", quantity_kg=Decimal(kg), harvest_date=date(2026, 6, 1))
    for lot, kg in [("A", "4000.00"), ("B", "4400.00")]
]


def event(idx, lot, kg, kind="harvest"):
    e = dict(
        custody_event_id=idx,
        harvest_lot_id=lot,
        event_type=kind,
        quantity_kg=Decimal(kg),
        occurred_at=datetime(2026, 6, 1 + idx, tzinfo=UTC),
        event_details={},
    )
    return {**e, "content_hash": custody_event_hash_of(e)}


EVENTS = [event(1, "A", 4000), event(2, "B", 4400), event(3, "B", 100, "sales")]
SALE = dict(custody_event_id=3, receipt_line="invoice-1/4", currency="YER", unit_price="17.5")


def request(**changes):
    return HarvestReconciliationRequest(
        **{"lot_ids": ["A", "B"], "harvested_area_ha": "2", **changes}
    )


def test_each_lot_once_one_harvested_area_and_no_sale_in_the_yield_digest():
    before = measure_harvest(SEASON, LOTS, EVENTS[:2], request())
    after = measure_harvest(SEASON, LOTS, EVENTS, request(lot_ids=["B", "A"], sales=[SALE]))
    assert after["quantity_kg"] == 8400
    assert after["actual_yield_kg_ha"] == 4200
    assert after["actual_yield_t_ha"] == Decimal("4.200")
    assert before["harvest_digest"] == after["harvest_digest"]
    assert after["sold_quantity_kg"] == 100


@pytest.mark.parametrize(
    "changes",
    [
        {"lot_ids": ["A", "A"]},
        {"lot_ids": []},
        {"harvested_area_ha": 0},
        {"harvested_area_ha": "NaN"},
        {"sales": [SALE, SALE]},
        {"sales": [{**SALE, "currency": "usd"}]},
        {"sales": [{**SALE, "unit_price": 0}]},
        {"sales": [{**SALE, "amount": 42}]},
        {"sales": [{**SALE, "receipt_line": " "}]},
        {"sales": [{**SALE, "unit_price": True}]},
        {"sales": [SALE], "reversals": [dict(custody_event_id=3, receipt_line="r", reason="void")]},
    ],
)
def test_bad_request_rejected(changes):
    with pytest.raises(ValidationError):
        request(**changes)


@pytest.mark.parametrize(
    "season,lots,events,req",
    [
        ({"crops": '["wheat","barley"]'}, LOTS, EVENTS, {}),
        ({"status": "planned"}, LOTS, EVENTS, {}),
        ({"actual_yield_kg_ha": 4201}, LOTS, EVENTS, {}),
        ({"harvest_digest": "a" * 64}, LOTS, EVENTS, {}),
        ({}, LOTS, EVENTS, {"harvested_area_ha": 3}),
        ({}, LOTS, EVENTS, {"lot_ids": ["A"]}),
        ({}, [LOTS[0], {**LOTS[1], "crop": "barley"}], EVENTS, {}),
        ({}, [LOTS[0], {**LOTS[1], "quantity_kg": Decimal(4300)}], EVENTS, {}),
        ({}, LOTS, EVENTS[1:], {}),
        ({}, LOTS, EVENTS + [event(4, "A", 4000)], {}),
        ({}, LOTS, EVENTS + [event(4, "B", 4400, "sales")], {}),
        ({}, LOTS, EVENTS[:2] + [{**EVENTS[2], "quantity_kg": Decimal(101)}], {}),
        ({}, LOTS, EVENTS, {"sales": [{**SALE, "custody_event_id": 1}]}),
    ],
)
def test_incomplete_or_conflicting_proof_cannot_be_sealed(season, lots, events, req):
    with pytest.raises(HTTPException) as e:
        measure_harvest({**SEASON, **season}, lots, events, request(**req))
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_flag_off_and_unprivileged_user_never_post(monkeypatch):
    monkeypatch.delenv("FEATURE_FARM_OPERATIONS_LEDGER", raising=False)
    conn = AsyncMock()
    row = await read_harvest_economics(conn, tenant_id=TENANT, field_id="f1", season_id="s1")
    assert row["available"] is False
    actor = UserSchema("u", TENANT, UserRole.OWNER, "owner")
    with pytest.raises(HTTPException) as e:
        await reconcile_harvest(
            conn, user=actor, field_id="f1", season_id="s1", req=request(sales=[SALE])
        )
    assert e.value.status_code == 404
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    actor.role = UserRole.VIEWER
    with pytest.raises(HTTPException) as e:
        await reconcile_harvest(
            conn, user=actor, field_id="f1", season_id="s1", req=request(sales=[SALE])
        )
    assert e.value.status_code == 403
    conn.execute.assert_not_awaited()


def test_lot_cannot_post_past_a_closed_season():
    with pytest.raises(HTTPException, match="lot_date_outside_harvest_window"):
        measure_harvest(
            {**SEASON, "status": "closed", "season_end": date(2026, 5, 15)}, LOTS, EVENTS, request()
        )


@pytest.mark.parametrize(
    "changes", [{"source": " HARVEST_CUSTODY "}, {"revenue_id": "rev_custody_123"}]
)
def test_manual_revenue_cannot_claim_a_custody_identity(changes):
    from api.routers.farm_operations_ledger import RevenueRecordIn

    fields = dict(season_id="s1", revenue_date=date(2026, 6, 4), quantity=100, unit_price=17.5)
    assert RevenueRecordIn(**fields).amount == 1750
    with pytest.raises(ValidationError, match="reserved_harvest_revenue_source"):
        RevenueRecordIn(**fields, **changes)


@pytest.mark.asyncio
async def test_sales_replay_refunds_and_financial_conflicts(monkeypatch):
    from api.harvest_models import _book_sales
    from api.routers import farm_operations_ledger as ledger

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    conn = AsyncMock()
    writer = AsyncMock(return_value="rev_custody_3")
    monkeypatch.setattr(ledger, "_write_harvest_receipt", writer)
    stored = dict(
        field_id="f1",
        season_id="s1",
        quantity=100,
        unit_price=17.5,
        currency="YER",
        harvest_receipt_line="invoice-1/4",
        harvest_reversal_ref=None,
        harvest_reversal_reason=None,
    )
    sale = request(sales=[SALE])
    refund = request(reversals=[dict(custody_event_id=3, receipt_line="refund-1", reason="void")])
    args = (conn, (TENANT, "f1", "s1"), "u", {3: EVENTS[2]})
    conn.fetchrow.return_value = None
    conn.fetchval.return_value = None
    assert await _book_sales(*args, sale) == ([3], [])
    assert writer.await_args.args[-1] == Decimal(1750)
    conn.fetchrow.return_value = stored
    assert await _book_sales(*args, sale) == ([], [])
    with pytest.raises(HTTPException, match="sale_posting_conflict"):
        await _book_sales(*args, request(sales=[{**SALE, "unit_price": "17.55"}]))
    assert await _book_sales(*args, refund) == ([], [3])
    conn.fetchrow.return_value = {
        **stored,
        "harvest_reversal_ref": "refund-1",
        "harvest_reversal_reason": "void",
    }
    assert await _book_sales(*args, refund) == ([], [])
    with pytest.raises(HTTPException, match="sale_already_reversed"):
        await _book_sales(*args, sale)
    assert writer.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pending,unpriced", [(0, 0), (1, 0), (0, 1)])
async def test_only_complete_recorded_sales_and_costs_have_a_margin(monkeypatch, pending, unpriced):
    from core import farm_operations_ledger as ledger
    from core.farm_costing import ActualCostLine

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    conn = AsyncMock()
    conn.fetchrow.return_value = dict(sales=2, pending=pending, reversed=0)
    actual = ActualCostLine("op", "s1", "harvest", actual_cost=300)
    from api.farm_ledger_amounts import SeasonIncome

    monkeypatch.setattr(
        "api.harvest_models.report_income",
        AsyncMock(
            return_value=SeasonIncome(
                "YER", 7700, "farm_revenue_records", "unpriced_custody" if pending else None
            )
        ),
    )
    monkeypatch.setattr(ledger, "fetch_budget_and_actual", AsyncMock(return_value=([], [actual])))
    monkeypatch.setattr(ledger, "fetch_unpriced_work", AsyncMock(return_value=(unpriced, [])))
    result = await read_harvest_economics(
        conn,
        tenant_id=TENANT,
        field_id="f1",
        season_id="s1",
        user=UserSchema("u", TENANT, UserRole.OWNER, "owner"),
    )
    if pending or unpriced:
        assert not result["available"] and result["gross_margin"] is None
    else:
        assert result["available"] and result["gross_margin"] == 7400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "book,operations,pending,spent,reason,amount",
    [
        (1000, None, False, "0.00", None, 1000),
        (None, 900, False, "0.00", None, 900),
        (1000, 900, False, "0.00", "revenue_overlap", None),
        (None, 900, True, "0.00", "unpriced_custody", None),
        (None, None, False, "0.00", "missing_revenue", None),
        (1000, None, False, "40.00", "book_expenses", None),
        (None, 900, False, "40.00", "book_expenses", None),
    ],
)
async def test_reports_never_invent_zero_or_double_count_income(
    book, operations, pending, spent, reason, amount
):
    from api.farm_ledger_amounts import report_income

    conn = AsyncMock()
    conn.fetchrow.side_effect = [
        {"farm_id": "farm1", "field_id": "f1", "has_book": True},
        dict(unpriced=int(pending), posted=1, sealed=True, typed=False),
    ]
    rows = []
    for source, value in [("farm_ledger_entries", book), ("farm_revenue_records", operations)]:
        if value is not None:
            rows.append(dict(source=source, currency="YER", amount=value, invalid=False))
    outside = {"currency": "YER", "entries": 1, "income": "25.00", "expense": spent}
    conn.fetch.side_effect = [rows, [{"currency": "YER"}], [outside]]
    user = UserSchema("u", TENANT, UserRole.OWNER, "owner")
    income = await report_income(conn, user, "s1")
    assert income.reason == reason and income.amount == amount
    assert income.metadata["farm_book"]["totals"] == [outside]
    # only a sale that is the margin's revenue is left out of what is outside it
    counted = conn.fetch.await_args_list[2].args[3:]
    assert counted == (("farm1", "f1", "YER") if book and not operations else (None, None, None))
    if reason:
        assert income.metadata["note_ar"]


@pytest.mark.asyncio
async def test_profitability_cannot_read_other_farm(monkeypatch):
    from api import farm_scope
    from api.farm_ledger_amounts import report_income

    conn = AsyncMock()
    conn.fetchrow.return_value = dict(farm_id="farm2", field_id="f2", has_book=True)
    user = UserSchema("u", TENANT, UserRole.OWNER, "owner")
    monkeypatch.setattr(farm_scope, "allowed_on_server_farm", lambda *args: False)
    with pytest.raises(HTTPException) as exc:
        await report_income(conn, user, "s1")
    assert exc.value.status_code == 403
    conn.fetch.assert_not_awaited()
