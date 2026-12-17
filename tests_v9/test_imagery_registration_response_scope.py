"""Imagery registration must not disclose occupancy of other tenants' fields."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit
_CORE = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
_BBOX = [44.0, 15.0, 44.1, 15.1]
_A = "00000000-0000-0000-0000-0000000000a1"
_B = "00000000-0000-0000-0000-0000000000b1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("tenant", "peer"), [(_A, _B), (_B, _A)])
async def test_imagery_registration_response_is_invariant_to_peer_occupancy(
    monkeypatch, tenant, peer
):
    if str(_CORE) not in sys.path:
        sys.path.insert(0, str(_CORE))
    import api.main  # noqa: F401
    import api.routers.automation as automation
    from api.imagery_automation import ImageryAutomation

    tracker = ImageryAutomation()
    tracker.register_field("own-existing", _BBOX, tenant_id=tenant)
    monkeypatch.setattr(automation, "imagery_automation", tracker)

    async def own_field(user, field_id):
        assert str(user.tenant_id) == tenant
        assert field_id == "own-new"

    monkeypatch.setattr(automation, "_require_field_in_caller_tenant", own_field)
    user = SimpleNamespace(tenant_id=tenant)
    req = SimpleNamespace(field_id="own-new", bbox=_BBOX)
    first = await automation.imagery_register_field_endpoint(req=req, user=user)
    assert first["registered"] is True
    assert first["total_tracked"] == 2

    tracker.register_field("peer-field", _BBOX, tenant_id=peer)
    tracker.register_field("legacy-unowned", _BBOX)
    again = await automation.imagery_register_field_endpoint(req=req, user=user)
    assert again == first
    assert tracker.tracked_count() == 4
    assert tracker.tenant_status(tenant)["tracked_fields"] == 2
