"""Read-only stress recovery from an independently approved field snapshot.

A reservation here is a requirement for review. It never writes a hold, grants
a water right, changes a plan limit or authorizes a device. All costs are
scenario estimates at one explicit head, efficiency and tariff.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

from core.engines.water_cost import KWH_PER_M3_PER_M

from shared.agronomy.numeric_validation import MIN_APPLICATION_EFFICIENCY
from shared.agronomy.scheduled_depth import application_block
from shared.water_ledger_version import safe_ledger_depth


def _number(value: Any) -> float | None:
    if type(value) not in (int, float, Decimal):
        return None
    try:
        value = float(value)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _label(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() == value and value else None


def _energy(result: dict, profile: dict) -> None:
    head = _number(profile.get("total_dynamic_head_m"))
    efficiency = _number(profile.get("wire_to_water_efficiency"))
    volume = result["gross_volume_m3"]
    if not head or not efficiency or efficiency > 1:
        return
    intensity = KWH_PER_M3_PER_M * head / efficiency
    energy = _number(volume * intensity)
    if not energy:
        return
    result.update(total_dynamic_head_m=head, wire_to_water_efficiency=efficiency, energy_kwh=energy)
    currency = _label(profile.get("currency"))
    tariff = _number(profile.get("tariff_per_kwh"))
    prior = _number(profile.get("season_pumped_m3"))
    if not currency or not currency.isascii() or not currency.isalpha() or len(currency) != 3:
        return
    if tariff is None or prior is None:
        return
    result.update(
        currency=currency.upper(),
        tariff_per_kwh=tariff,
        season_pumped_m3=prior,
        season_cost_after=_number((prior + volume) * intensity * tariff),
    )


def pumping_proposal(version: dict, season_id: str | None, profile: dict) -> dict:
    """Only the locked field reader supplies this profile outside isolated tests."""
    net = safe_ledger_depth(version)
    figures = version["figures"]
    blockers = []
    field_version = _label(profile.get("field_version"))
    calibration = _label(profile.get("calibration_id"))
    result = {
        "strategy": "stress_recovery",
        "review_only": True,
        "source": "fields.irrigation_efficiency_pct",
        "field_version": field_version,
        "calibration_id": calibration,
        "net_irrigation_mm": net,
        "gross_irrigation_mm": None,
        "gross_volume_m3": None,
        "reservation_m3": None,
        "energy_kwh": None,
        "season_cost_after": None,
        "blockers": blockers,
    }
    if not net or figures["applied_water_status"] != "recorded":
        blockers.append("ledger_need_unproven")
    if (
        not season_id
        or profile.get("season_id") != season_id
        or any(profile.get(key) != figures[key] for key in ("tenant_id", "field_id"))
    ):
        blockers.append("profile_scope_mismatch")
    if (
        not calibration
        or not field_version
        or profile.get("approved_field_version") != field_version
    ):
        blockers.append("calibration_not_current")
    if profile.get("maintenance_since_calibration") is not False:
        blockers.append("maintenance_clearance_missing")
    pct = _number(profile.get("efficiency_pct"))
    area = _number(profile.get("area_ha"))
    if not pct or not MIN_APPLICATION_EFFICIENCY * 100 <= pct <= 100:
        blockers.append("invalid_field_efficiency")
    if not area:
        blockers.append("invalid_area")
    if blockers:
        return result

    application = application_block(net, pct / 100, volumes_are_net=False)
    gross = application["gross_irrigation_mm"]
    volume = _number(gross * 10 * area)
    if not volume or not math.isfinite(gross):
        blockers.append("invalid_volume")
        return result
    result.update(application, area_ha=area, gross_volume_m3=volume)
    for cap in ("allocation_remaining_m3", "source_remaining_m3"):
        available = _number(profile.get(cap))
        result[cap] = available
        if available is None or available < volume:
            blockers.append(cap)
    if not blockers:
        result["reservation_m3"] = volume
    _energy(result, profile)
    return result
