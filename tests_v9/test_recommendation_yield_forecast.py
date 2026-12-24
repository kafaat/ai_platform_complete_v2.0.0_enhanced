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
