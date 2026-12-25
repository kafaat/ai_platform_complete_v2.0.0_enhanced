"""Issue-time harvest baselines remain distinct from the uncalibrated model."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))


def test_two_requests_in_the_same_second_can_be_linked_without_collision(monkeypatch):
    from datetime import datetime

    from core import internal_orchestrator as engine
    from core.canonical_schemas import UserRole, UserSchema

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 1, tzinfo=tz)

    monkeypatch.setattr(engine, "datetime", FixedClock)
    tenant = "00000000-0000-0000-0000-000000000001"
    actor = UserSchema(
        "u", tenant, UserRole.OWNER, "owner", farm_access_all=True, farm_scope_loaded=True
    )

    def issue():
        return engine.orchestrate_recommendation(
            user=actor,
            tenant_id=tenant,
            farm_id="farm",
            field_id="f1",
            crop="wheat",
            validation={"quality_grade": "HIGH"},
        )

    a, b = issue(), issue()
    assert a.delivered and b.delivered
    assert a.base_recommendation["predicted_yield_t_ha"] is None
    assert a.rec_id != b.rec_id and len(a.rec_id) <= 64


@pytest.mark.parametrize("case", ["model_value", "zero_model_value", "farm_not_granted"])
def test_a_baseline_never_replaces_a_model_value_or_reaches_an_ungranted_farm(case):
    import asyncio
    import copy

    from api.field_models import FieldRecommendationRequest
    from api.harvest_models import attach_yield_forecast
    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema("u", "00000000-0000-0000-0000-000000000001", UserRole.MANAGER, "manager")
    user.farm_scope_loaded = True
    user.farm_ids_access = ["elsewhere" if case == "farm_not_granted" else "farm"]
    value = {"model_value": 5.5, "zero_model_value": 0.0}.get(case)
    enriched = {
        "delivered": True,
        "timestamp": "2026-06-01T00:00:00+00:00",
        "base_recommendation": {"status": "issued", "predicted_yield_t_ha": value},
        "provenance": {},
    }
    before = copy.deepcopy(enriched)
    request = FieldRecommendationRequest(field_id="f1", farm_id="farm", crop="wheat")
    # With no connection to read from, any attempt at a baseline leaves its trace.
    asyncio.run(attach_yield_forecast(None, user, request, enriched, "s1"))
    assert enriched == before
