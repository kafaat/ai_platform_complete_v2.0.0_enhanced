"""Network-to-cost reader: synthetic machine identities and the legacy pivot alias."""

from __future__ import annotations

import sys
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from api.feasibility_models import _network_plan_period_totals  # noqa: E402

pytestmark = pytest.mark.unit


def _alias_payload():
    pivot = {
        "machine_id": "pivot-a",
        "field_id": "north",
        "system_type": "center_pivot",
        "area_ha": 50,
    }
    return {
        "content_digest": "a" * 64,
        "status": "pass",
        "selected_machines": [pivot],
        "selected_pivots": [deepcopy(pivot)],
        "reservoir_balance": {
            "hourly_scenario": {
                "basis": "hourly_fixed_duty_planning",
                "status": "demand_met",
                "hours": [{"delivered_m3": 50, "energy_used_kwh": 10}],
            }
        },
    }


@pytest.mark.parametrize(
    "mutation", ["different_machine", "different_area", "missing_pivot", "nonpivot_alias"]
)
def test_farmland_network_alias_refuses_conflicting_selection(mutation):
    payload = _alias_payload()
    if mutation == "different_machine":
        payload["selected_pivots"][0]["machine_id"] = "pivot-b"
    elif mutation == "different_area":
        payload["selected_pivots"][0]["area_ha"] = 25
    elif mutation == "missing_pivot":
        payload["selected_pivots"] = []
    else:
        payload["selected_machines"][0]["system_type"] = "drip"
        payload["selected_pivots"][0]["system_type"] = "drip"
    with pytest.raises(ValueError, match="selected_pivots: alias"):
        _network_plan_period_totals(payload, payload["content_digest"])


@pytest.mark.parametrize(
    "variant", ["canonical", "legacy_only", "pump_only", "mixed_systems"]
)
def test_farmland_network_alias_preserves_supported_selection(variant):
    payload = _alias_payload()
    if variant == "legacy_only":
        del payload["selected_machines"]
    elif variant == "pump_only":
        payload["selected_machines"] = []
        payload["selected_pivots"] = []
    elif variant == "mixed_systems":
        payload["selected_machines"].append(
            {"machine_id": "drip-a", "field_id": "north", "system_type": "drip"}
        )
    result = _network_plan_period_totals(payload, payload["content_digest"])
    assert result["subject"]["field_id"] == (None if variant == "pump_only" else "north")
    assert result["simulated_water_m3"] == 50
    assert result["source_digest_verified"] is None
