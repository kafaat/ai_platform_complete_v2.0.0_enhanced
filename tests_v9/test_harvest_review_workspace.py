"""Contract shared by the web and mobile review screens."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from api.harvest_models import read_harvest_review
from core.canonical_schemas import UserRole, UserSchema
from core.engines.harvest_traceability import custody_event_hash_of
from fastapi import HTTPException

TENANT = "00000000-0000-0000-0000-000000000001"


def event(kind, qty, eid):
    e = dict(
        harvest_lot_id="A",
        event_type=kind,
        quantity_kg=Decimal(qty),
        occurred_at=datetime(2026, 1, 1, eid, tzinfo=UTC),
        custody_event_id=eid,
        event_details={},
    )
    return dict(e, content_hash=custody_event_hash_of(e), event_details="{}")


def fixture(events, receipts=None):
    db = AsyncMock()
    db.fetchrow.return_value = dict(
        season_id="S",
        field_id="F",
        farm_id="farm",
        area_ha=2,
        harvested_area_ha=None,
        harvest_digest=None,
        crops='["wheat"]',
        sowing_date=date(2025, 12, 1),
        season_end=None,
        status="active",
    )
    lots = [
        dict(
            harvest_lot_id="A",
            quantity_kg=Decimal("100"),
            crop="wheat",
            harvest_date=date(2026, 1, 1),
            status="harvested",
        )
    ]
    db.fetch.side_effect = [lots, events] if receipts is None else [lots, events, receipts]
    return db


async def read(db, user=None):
    return await read_harvest_review(
        db,
        user=user or UserSchema("u", TENANT, UserRole.OWNER, "owner"),
        field_id="F",
        season_id="S",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line,refund,status",
    [(None, None, "unpriced"), ("r1", None, "posted"), ("r1", "ref", "reversed")],
)
async def test_exact_sale_status_and_proof(monkeypatch, line, refund, status):
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    receipts = (
        []
        if line is None
        else [dict(custody_event_id=2, harvest_receipt_line=line, harvest_reversal_ref=refund)]
    )
    db = fixture([event("harvest", 100, 1), event("sales", 40, 2)], receipts)
    review = await read(db)
    assert review["ledger_enabled"] and review["lots"][0]["weighed"]
    assert review["crops"] == ["wheat"] and review["sales"][0]["status"] == status
    assert review["sales"][0]["receipt_line"] == line
    assert db.fetch.call_args.args[1:] == (TENANT, "F", "S")


@pytest.mark.asyncio
async def test_no_financial_query_or_false_receipt_status_when_off(monkeypatch):
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "false")
    review = await read(fixture([event("harvest", 100, 1), event("sales", 40, 2)]))
    assert not review["ledger_enabled"]
    assert review["sales"][0]["quantity_kg"] == 40
    assert (
        review["sales"][0].get("status") is None and review["sales"][0].get("receipt_line") is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events,n",
    [
        ([], 0),
        ([event("harvest", 99, 1)], 1),
        ([event("harvest", 100, 1), event("harvest", 100, 2)], 2),
    ],
)
async def test_incomplete_or_conflicting_weighing(monkeypatch, events, n):
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "false")
    lot = (await read(fixture(events)))["lots"][0]
    assert not lot["weighed"] and lot["harvest_events"] == n


@pytest.mark.asyncio
async def test_integrity_and_scope_fail_closed():
    db = fixture([dict(event("harvest", 100, 1), quantity_kg=Decimal("80"))])
    with pytest.raises(HTTPException) as ex:
        await read(db)
    assert ex.value.detail == "custody_hash_not_verified"
    other = UserSchema("m", TENANT, UserRole.MANAGER, "manager")
    other.farm_scope_loaded = True
    other.farm_ids_access = ["elsewhere"]
    denied = fixture([])
    with pytest.raises(HTTPException) as ex:
        await read(denied, other)
    assert ex.value.status_code == 403 and not denied.fetch.called
