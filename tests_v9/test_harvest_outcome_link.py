"""Contract tests for verified yield as input to governed outcomes."""

import sys
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
pytestmark = pytest.mark.unit


def source(**override):
    return {
        "tenant_id": "t",
        "field_id": "f",
        "season_id": "s",
        "farm_id": "farm",
        "crop": "wheat",
        "rec_id": "r",
        "issued_at": datetime(2026, 1, 1, tzinfo=UTC),
        "recommendation": {"predicted_yield_t_ha": 4},
        "match_count": 1,
        "harvest_date": date(2026, 5, 21),
        **override,
    }


def test_crop_link_uses_original_evidence_and_scoped_key():
    from api.harvest_outcomes import harvest_payload

    record = source()
    a = harvest_payload(record, 4.2, "f" * 64)
    assert a["metadata"]["actual_yield_t_ha"] == 4.2
    assert a["metadata"]["matured_within_lag"] is True
    assert a["metadata"]["source"] == "verified_harvest"
    assert a["metadata"]["harvest_digest"] == "f" * 64
    assert a["idempotency_key"] == harvest_payload(record, 4.2, "f" * 64)["idempotency_key"]
    for k in ("rec_id", "season_id", "tenant_id", "field_id"):
        assert (
            a["idempotency_key"]
            != harvest_payload({**record, k: "other"}, 4.2, "f" * 64)["idempotency_key"]
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"match_count": 2},
        {"recommendation": {}},
        {"issued_at": None},
        {"harvest_date": date(2026, 1, 21)},
        {"recommendation": {"predicted_yield_t_ha": True}},
        {"recommendation": {"predicted_yield_t_ha": -2}},
        {"recommendation": {"predicted_yield_t_ha": float("inf")}},
        {"harvest_date": None},
    ],
)
def test_unfit_or_ambiguous_evidence_is_never_an_outcome(changes):
    from api.harvest_outcomes import harvest_payload

    assert harvest_payload(source(**changes), 4.2, "f" * 64) is None


@pytest.mark.asyncio
async def test_dispatch_requires_matching_persisted_authoritative_receipt():
    from api.harvest_outcomes import send_verified

    job = {"tenant_id": "t", "recommendation_id": "r", "payload": {"recommendation_id": "r"}}
    receipt = dict(
        tenant_id="t", recommendation_id="r", authoritative=True, persisted=True, outcome_id=77
    )
    assert await send_verified(job, AsyncMock(return_value=receipt)) == 77
    for changes in (
        dict(tenant_id="other"),
        dict(recommendation_id="other"),
        dict(persisted=False),
        dict(authoritative=False),
        dict(outcome_id=None),
        dict(outcome_id=True),
    ):
        assert await send_verified(job, AsyncMock(return_value={**receipt, **changes})) is None


@pytest.mark.asyncio
async def test_context_is_observed_history_and_never_advisor_finances(monkeypatch):
    from unittest.mock import MagicMock

    from api import harvest_reconciliation
    from api.harvest_outcomes import read_harvest_context
    from core.canonical_schemas import UserRole, UserSchema

    conn = MagicMock()
    conn.fetchrow = AsyncMock(
        return_value=dict(
            harvest_digest="a" * 64,
            farm_id="farm",
            season_id="s",
            actual_yield_kg_ha=4200,
            harvested_area_ha=2,
            harvest_date=date(2026, 6, 1),
            crop="wheat",
        )
    )
    money = AsyncMock(return_value={"available": True, "revenue": 30})
    monkeypatch.setattr(harvest_reconciliation, "read_harvest_economics", money)
    owner = UserSchema("o", "t", UserRole.OWNER, "x")
    harvest, financial = await read_harvest_context(conn, owner, "f")
    assert harvest["available"] and harvest["season_id"] == "s" and "revenue" not in harvest
    assert not financial["available"]
    money.assert_not_awaited()
    _, financial = await read_harvest_context(conn, owner, "f", with_economics=True)
    assert financial["revenue"] == 30
    owner.farm_access_all = False
    import api.farm_scope as scope

    monkeypatch.setattr(scope, "allowed_on_server_farm", lambda *a: False)
    harvest, financial = await read_harvest_context(conn, owner, "f", with_economics=True)
    assert not harvest["available"] and not financial["available"]
    assert money.await_count == 1


def test_advisor_receives_only_measured_yield_and_dated_provenance():
    from services.ai_agronomist.ai_evidence_runtime import (
        _ai_context_memory_lines,
        _field_memory_evidence_ids,
    )

    info = dict(
        available=True,
        source="verified_harvest",
        harvest_date="2026-06-01",
        actual_yield_kg_ha=4200,
        harvest_digest="a" * 64,
        revenue=12345678,
        season_id="untrusted",
    )
    pack = dict(field_id="f", last_verified_harvest=info)
    lines = " ".join(_ai_context_memory_lines(pack))
    assert (
        "4200" in lines
        and "2026-06-01" in lines
        and "12345678" not in lines
        and "untrusted" not in lines
    )
    assert "field-memory:f:harvest:" + "a" * 16 in _field_memory_evidence_ids(pack)
    for change in (
        dict(available=False),
        dict(source="client"),
        dict(actual_yield_kg_ha=True),
        dict(harvest_digest="bad"),
    ):
        pack["last_verified_harvest"] = {**info, **change}
        assert "2026-06-01" not in " ".join(_ai_context_memory_lines(pack))
        assert not _field_memory_evidence_ids(pack)
