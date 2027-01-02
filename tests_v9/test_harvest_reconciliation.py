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


def test_harvest_revalidates_stored_evidence_even_with_a_matching_content_hash():
    weighing = {**EVENTS[0], "event_details": {"scale_ticket": _ticket(net_kg=3999)}}
    batch = event(3, "B", 100, "manufacturing")
    batch["event_details"] = {"input_kg": 100, "output_kg": 98}
    for record in (weighing, batch):
        record["content_hash"] = custody_event_hash_of(record)
    with pytest.raises(HTTPException, match="invalid_scale_ticket") as error:
        measure_harvest(SEASON, LOTS, [weighing, EVENTS[1]], request())
    assert error.value.status_code == 409
    with pytest.raises(HTTPException, match="invalid_manufacturing_evidence") as error:
        measure_harvest(SEASON, LOTS, [*EVENTS[:2], batch], request())
    assert error.value.status_code == 409


def test_scale_ticket_cannot_be_attached_to_a_sale():
    from api.harvest_models import CustodyEventCreateRequest

    with pytest.raises(ValidationError, match="scale_ticket_requires_harvest"):
        CustodyEventCreateRequest(
            event_type="sales",
            occurred_at="2026-06-02T00:00:00Z",
            quantity_kg=4000,
            event_details={"scale_ticket": _ticket()},
        )


def test_manufacturing_cannot_consume_restricted_stock_or_omit_quantity():
    from core.engines.harvest_traceability import custody_event_refusal, transition_refusal

    assert transition_refusal("manufacturing", "stored") is None
    for status in ("sold", "rejected", "processed"):
        assert transition_refusal("manufacturing", status)
    assert transition_refusal("manufacturing", "stored", quality_grade="reject")
    assert transition_refusal("sales", "processed")
    assert transition_refusal("quality_check", "processed") is None
    args = dict(
        event_type="manufacturing",
        occurred_at=EVENTS[1]["occurred_at"],
        lot_quantity_kg=4400,
        harvest_date=LOTS[1]["harvest_date"],
        last_occurred_at=None,
        outgoing_kg_so_far=0,
        now=EVENTS[2]["occurred_at"],
    )
    assert custody_event_refusal(**args, quantity_kg=10) is None
    assert custody_event_refusal(**args, quantity_kg=None)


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


def _ticket(**changes):
    return (
        dict(
            scale_id="scale-A",
            ticket_id="ticket-1",
            calibrated_at="2026-01-01T00:00:00Z",
            calibration_valid_until="2027-01-01T00:00:00Z",
            calibration_ref="cal-01",
            evidence_ref="receipt",
            source="manual_transcription",
            net_kg=4000,
        )
        | changes
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"net_kg": 3999},
        {"ticket_id": " "},
        {"scale_id": ""},
        {"calibrated_at": "2026-09-01T00:00:00Z"},
        {"calibration_valid_until": "2026-06-02T00:00:00Z"},
        {"calibration_ref": ""},
        {"source": "authenticated_device"},
        {"device_verified": True},
    ],
)
def test_scale_ticket_requires_corresponding_mass_and_current_calibration(changes):
    from api.harvest_models import CustodyEventCreateRequest

    with pytest.raises(ValidationError):
        CustodyEventCreateRequest(
            event_type="harvest",
            occurred_at="2026-06-02T00:00:00Z",
            quantity_kg=4000,
            event_details={"scale_ticket": _ticket(**changes)},
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"input_kg": 9},
        {"input_kg": 9, "output_kg": 7},  # balanced, but conflicts with the custody quantity
        {"output_kg": 7.999},
        {"waste_kg": -1},
        {"output_kg": 0, "waste_kg": 10},
        {"output_kg": True},
        {"waste_kg": 0},
        {"output_batch_id": "MILL"},
        {"listing_id": "any"},
    ],
)
def test_manufacturing_requires_exact_balance_and_distinct_batch(changes):
    from api.harvest_models import CustodyEventCreateRequest

    details = dict(
        batch_id="mill",
        supply_id=TENANT,
        factory_id="mill1",
        input_kg=10,
        output_kg=8,
        waste_kg=2,
        product="flour",
        output_batch_id="flour42",
        evidence_ref="proof",
    )
    with pytest.raises(ValidationError):
        CustodyEventCreateRequest(
            event_type="manufacturing",
            occurred_at="2026-06-02T00:00:00Z",
            quantity_kg=10,
            event_details=details | changes,
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"consent": False},
        {"consent": 1},
        {"consent": "true"},
        {"farmer_id": "someone_else"},
        {"credit_score": 4},
        {"evidence_ref": ""},
    ],
)
def test_referral_consent_is_strict_and_assignment_is_server_side(changes):
    from api.farm_ledger_amounts import CommercialCommand

    data = dict(
        kind="finance_referral",
        membership_id=TENANT,
        provider_id="partner",
        purpose="inputs",
        consent=True,
        valid_until="2027-06-02",
        evidence_ref="c",
    )
    with pytest.raises(ValidationError):
        CommercialCommand(farm_id="farm", commercial=data | changes)
