"""Civil harvest dates can be east of UTC. A physical measurement must already exist."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from api import harvest_models as hr
from core.engines.harvest_traceability import custody_event_hash_of
from fastapi import HTTPException

pytestmark = pytest.mark.unit


def test_local_harvest_day_and_no_future_weighing(monkeypatch):
    now = datetime(2026, 1, 1, 21, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(hr, "datetime", Clock)
    day = now.date() + timedelta(days=1)
    season = dict(
        field_id="f",
        season_id="s",
        crops=["wheat"],
        sowing_date=now.date() - timedelta(days=100),
        status="active",
        area_ha=2,
        harvest_digest=None,
        actual_yield_kg_ha=None,
    )
    lot = dict(harvest_lot_id="a", quantity_kg=Decimal(4000), harvest_date=day, crop="wheat")
    request = hr.HarvestReconciliationRequest(harvested_area_ha=2, lot_ids=["a"])

    def seal(at):
        event = dict(
            harvest_lot_id="a",
            custody_event_id=7,
            event_type="harvest",
            event_details={},
            quantity_kg=Decimal(4000),
            occurred_at=at,
        )
        event["content_hash"] = custody_event_hash_of(event)
        return hr.measure_harvest(season, [lot], [event], request)

    assert seal(now - timedelta(minutes=1))["actual_yield_t_ha"] == 2
    with pytest.raises(HTTPException, match="future_weighing"):
        seal(now + timedelta(seconds=30))
    lot["harvest_date"] = day + timedelta(days=1)
    with pytest.raises(HTTPException, match="lot_date_outside_harvest_window"):
        seal(now)
