"""Owner season transitions must invalidate a prior feasibility snapshot."""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api import persisted_canonical_repositories as nutrients
from api.feasibility_models import canonical_digest
from api.persisted_canonical_repositories import ExpenseScope, booked_expenses


@pytest.mark.asyncio
async def test_same_receipt_updates_season_dependency(monkeypatch):
    monkeypatch.delenv("SAHOOL_BOOK_POLICY_JSON", raising=False)
    monkeypatch.delenv("SAHOOL_BOOK_POLICY_SHA256", raising=False)
    scope = ExpenseScope(field_id="f", season_id="s")
    row = dict(
        currency="YER",
        amount=Decimal("10.00"),
        entries=1,
        entries_digest="e" * 64,
        capex=0,
        opex=0,
        unclassified=Decimal("10.00"),
        unmapped_entries=1,
    )
    conn = AsyncMock()
    tenant = str(uuid4())
    reports = []
    for status in ("active", "closed", None):
        conn.fetch.return_value = [dict(row, season_status=status)]
        reports.append(await booked_expenses(conn, tenant, scope))
    assert len({canonical_digest(r) for r in reports}) == 3
    assert all(r["totals"] == reports[0]["totals"] for r in reports)
    conn.fetch.return_value = []
    empty = await booked_expenses(conn, tenant, scope)
    assert empty["season_status"] is None and empty["totals"] == []


@pytest.mark.asyncio
async def test_same_nutrient_ledger_updates_season_dependency(monkeypatch):
    tenant = str(uuid4())
    scope = nutrients.NutrientScope(field_id="f", season_ids=["one", "two"])
    conn = AsyncMock()
    monkeypatch.setattr(
        nutrients,
        "nutrient_ledger_from_row",
        lambda r: SimpleNamespace(
            tenant_id=tenant,
            field_id="f",
            season_id=r["season_id"],
            crop_id="wheat",
            as_of=datetime(2025, 1, 1, tzinfo=UTC),
            ledger_digest="c" * 64,
            status="verified",
            verified_operation_ids=(),
            balances=(),
            limitations=(),
        ),
    )
    monkeypatch.setattr(nutrients, "ledger_inconsistencies", lambda _: [])
    reports = []
    for status in ("active", "closed"):
        conn.fetch.return_value = [
            dict(
                season_id="one",
                season_status="closed",
                season_sowing_date=date(2024, 1, 1),
                season_calendar_end=date(2024, 6, 1),
            ),
            dict(
                season_id="two",
                season_status=status,
                season_sowing_date=date(2024, 7, 1),
                season_calendar_end=None,
            ),
        ]
        reports.append(await nutrients.stored_nutrient_seasons(conn, tenant, scope))
    assert reports[0]["comparison_digest"] != reports[1]["comparison_digest"]
    assert reports[0]["seasons"][1]["season_status"] == "active"
    assert reports[1]["seasons"][1]["season_status"] == "closed"
