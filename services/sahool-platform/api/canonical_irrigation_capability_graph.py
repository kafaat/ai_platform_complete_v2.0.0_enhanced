"""M2.8 unified irrigation capability graph.

This module composes governed well, hydraulic, irrigation-machine,
sprinkler/runoff, energy and controller capabilities into one deterministic,
fail-closed operational envelope for the irrigation MPC boundary.

It does not dispatch commands and does not mutate any source capability.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from itertools import pairwise
from typing import Any

from api.canonical_energy_microgrid_capability import (
    BATTERY_OBSERVATION_EXPIRED,
    BATTERY_SHARED_ALLOCATION_REQUIRED,
    ENERGY_REQUALIFICATION_REQUIRED,
    ENERGY_VERSION_MISMATCH,
    battery_energy_evidence_current,
    battery_envelopes_within_budget,
)
from api.canonical_energy_microgrid_capability import (
    PRODUCT_VERSION as ENERGY_PRODUCT_VERSION,
)
from api.canonical_energy_microgrid_capability import (
    STANDARD_PRODUCT_VERSION as STANDARD_ENERGY_VERSION,
)
from api.canonical_energy_microgrid_capability import (
    SUPPORTED_PRODUCT_VERSIONS as SUPPORTED_ENERGY_VERSIONS,
)
from api.canonical_hydraulic_capability import (
    HYDRAULIC_REQUALIFICATION_REQUIRED,
    HYDRAULIC_VERSION_MISMATCH,
)
from api.canonical_hydraulic_capability import (
    PRODUCT_VERSION as HYDRAULIC_PRODUCT_VERSION,
)

SCHEMA_VERSION = "canonical_irrigation_capability_graph.v1"
PRODUCT_VERSION = "irrigation-capability-graph/1.2.0"
REQUIRED_LINKS = ("well", "hydraulic", "machine", "sprinkler", "energy", "controller")


def _digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _as_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return dict(value or {})


def _link_state(name: str, capability: dict[str, Any]) -> dict[str, Any]:
    status = str(capability.get("status") or "missing")
    eligible = bool(capability.get("operational_eligible"))
    reasons = list(capability.get("blocking_reasons") or [])
    if capability.get("reason") and capability.get("reason") not in reasons:
        reasons.append(str(capability["reason"]))
    digest = capability.get("capability_digest") or capability.get("profile_digest")
    if status != "verified" or not eligible:
        if not reasons:
            reasons = [f"{name.upper()}_CAPABILITY_NOT_OPERATIONAL"]
        state = "blocked"
    elif not isinstance(digest, str) or len(digest) != 64:
        state = "blocked"
        reasons = [f"{name.upper()}_CAPABILITY_DIGEST_REQUIRED"]
    else:
        state = "available"
    return {
        "link": name,
        "state": state,
        "status": status,
        "operational_eligible": eligible,
        "capability_digest": digest,
        "blocking_reasons": sorted(set(reasons)),
    }


@dataclass(frozen=True)
class CanonicalIrrigationCapabilityGraph:
    schema_version: str
    product_version: str
    generated_at: str
    effective_at: str
    tenant_id: str
    project_id: str
    field_id: str
    season_id: str
    well_id: str
    pump_id: str
    machine_id: str
    controller_id: str
    energy_system_id: str
    status: str
    operational_eligible: bool
    weakest_link: str | None
    maximum_flow_lps: float
    maximum_daily_volume_m3: float
    remaining_daily_volume_m3: float
    remaining_seasonal_volume_m3: float | None
    terminal_pressure_bar: float
    maximum_daily_depth_mm: float
    maximum_safe_depth_mm_event: float
    runoff_safety_factor: float
    specific_energy_kwh_m3: float | None
    minimum_rest_hours: float
    required_energy_load_ids: list[str]
    hourly_operating_windows: list[dict[str, Any]]
    controller_capabilities: dict[str, bool]
    link_states: list[dict[str, Any]]
    evidence: dict[str, Any]
    limitations: list[str]
    blocking_reasons: list[str]
    capability_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _controller_state(controller: dict[str, Any], machine_id: str) -> dict[str, Any]:
    controller_id = str(controller.get("controller_id") or controller.get("id") or "")
    bound_machine_id = str(controller.get("machine_id") or controller.get("asset_id") or "")
    blockers = list(controller.get("blocking_reasons") or [])
    if controller.get("status") != "verified" or controller.get("operational_eligible") is not True:
        blockers.append("CONTROLLER_CAPABILITY_NOT_OPERATIONAL")
    if not controller_id:
        blockers.append("CONTROLLER_IDENTITY_REQUIRED")
    if not bound_machine_id or bound_machine_id != machine_id:
        blockers.append("CONTROLLER_MACHINE_BINDING_MISMATCH")
    if str(controller.get("certification_status") or "") != "certified":
        blockers.append("CERTIFIED_CONTROLLER_REQUIRED")
    if str(controller.get("connection_status") or "") not in {"online", "connected"}:
        blockers.append("CONTROLLER_NOT_CONNECTED")
    if not bool(controller.get("telemetry_fresh")):
        blockers.append("CONTROLLER_TELEMETRY_STALE")
    capabilities = dict(controller.get("capabilities") or {})
    required = ("read_status", "read_position", "start_stop")
    for capability in required:
        if not bool(capabilities.get(capability)):
            blockers.append(f"CONTROLLER_CAPABILITY_{capability.upper()}_REQUIRED")
    digest = controller.get("capability_digest") or controller.get("evidence_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        blockers.append("CONTROLLER_CAPABILITY_DIGEST_REQUIRED")
    return {
        "status": "verified" if not blockers else "blocked",
        "operational_eligible": not blockers,
        "controller_id": controller_id,
        "machine_id": bound_machine_id or machine_id,
        "capabilities": capabilities,
        "capability_digest": digest,
        "blocking_reasons": sorted(set(blockers)),
    }


def _joint_power(
    profiles: Any, permitted: set[str], required: set[str]
) -> tuple[float | None, float | None]:
    """What every permitted load draws together, and this field's pump alone, as certified.

    ``None`` when a load's certified power, or which one is this pump, is not known.
    """
    total_kw = 0.0
    pumps: list[float] = []
    for load_id in sorted(permitted):
        profile = profiles.get(load_id) if isinstance(profiles, dict) else None
        kw = _number(profile.get("continuous_kw")) if isinstance(profile, dict) else None
        if kw is None or kw <= 0:
            return None, None
        if load_id in required and profile.get("load_type") == "main_pump":
            pumps.append(kw)
        total_kw += kw
    return (total_kw, pumps[0]) if len(pumps) == 1 else (None, None)


def _hourly_windows(
    *,
    energy: dict[str, Any],
    hydraulic_power_kw: float | None,
    solver_power_kw: float,
    required_load_ids: set[str],
) -> list[dict[str, Any]]:
    evidence = energy.get("evidence")
    profiles = evidence.get("load_profiles") if isinstance(evidence, dict) else None
    pump_demand_kw = max(hydraulic_power_kw or 0.0, solver_power_kw)
    windows: list[dict[str, Any]] = []
    for envelope in list(energy.get("hourly_envelopes") or []):
        permitted = set(str(item) for item in envelope.get("permitted_load_ids") or [])
        max_power = _number(envelope.get("maximum_continuous_load_kw")) or 0.0
        power_ok = hydraulic_power_kw is None or hydraulic_power_kw <= max_power + 1e-9
        loads_ok = required_load_ids.issubset(permitted)
        total_kw, certified_kw = _joint_power(profiles, permitted, required_load_ids)
        joint_ok = total_kw is not None and total_kw <= max_power + 1e-9
        # Another field on this source counts this pump at its certified power, for it does not know
        # its demand. A pump that needs more than that is not opened, or both would overdraw it.
        # The demand comes from products rounded at the sixth digit, so equal powers differ a little.
        pump_ok = certified_kw is None or pump_demand_kw <= certified_kw + 1e-5
        windows.append(
            {
                "hour": str(envelope.get("hour") or ""),
                "operational": bool(power_ok and loads_ok and pump_ok and joint_ok),
                "permitted_load_ids": sorted(permitted),
                "pump_demand_kw": round(pump_demand_kw, 6),
                "certified_pump_kw": certified_kw,
                "maximum_available_power_kw": round(max_power, 6),
                "maximum_starting_kva": round(
                    _number(envelope.get("maximum_starting_kva")) or 0.0, 6
                ),
                "energy_cost_per_kwh": round(
                    _number(envelope.get("energy_cost_per_kwh")) or 0.0, 6
                ),
                "renewable_fraction": round(_number(envelope.get("renewable_fraction")) or 0.0, 6),
                "reason_codes": sorted(
                    code
                    for code, failed in (
                        ("HYDRAULIC_POWER_EXCEEDS_ENERGY_WINDOW", not power_ok),
                        ("REQUIRED_ENERGY_LOAD_NOT_PERMITTED", not loads_ok),
                        (
                            "PUMP_DEMAND_EXCEEDS_CERTIFIED_LOAD",
                            loads_ok and not pump_ok,
                        ),
                        ("CERTIFIED_LOAD_POWER_UNKNOWN", loads_ok and total_kw is None),
                        (
                            "JOINT_POWER_LIMIT_EXCEEDED",
                            power_ok and loads_ok and total_kw is not None and not joint_ok,
                        ),
                    )
                    if failed
                ),
            }
        )
    return windows


def _strict_hour(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return None
        dt = dt.astimezone(UTC)
        return dt if not (dt.minute or dt.second or dt.microsecond) else None
    except (ValueError, OverflowError):
        return None


def _hex_digest(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _battery_planning_evidence(
    energy: dict[str, Any],
    required: set[str],
    pump_demand_kw: float,
    minimum_well_rest_hours: float,
) -> dict[str, Any] | None:
    """Expose physical limits for a battery-only *recommendation*, not authority.

    The conventional envelope's greedy tranches are left intact; a separately
    held owner plan may allocate actual runtime to another hour. Never infer
    physical capability from an exhausted tranche or infer a mixed-source plan.
    """
    evidence = energy.get("evidence") or {}
    obs = evidence.get("battery_observation") or {}
    profiles = evidence.get("load_profiles")
    windows = energy.get("hourly_envelopes")
    if (
        not isinstance(profiles, dict)
        or not required
        or not isinstance(windows, list)
        or not 1 <= len(windows) <= 24
        or not isinstance(obs, dict)
        or any(
            not isinstance(w, dict)
            or any(
                _number(w.get(key)) != 0
                for key in (
                    "pv_available_kw",
                    "grid_available_kw",
                    "generator_available_kw",
                )
            )
            for w in windows
        )
    ):
        return None
    hours = [_strict_hour(w.get("hour")) for w in windows]
    if any(h is None for h in hours) or len(set(hours)) != len(hours):
        return None
    if hours != sorted(hours):
        return None
    selected = [profiles.get(key) for key in sorted(required)]
    if any(not isinstance(row, dict) for row in selected):
        return None
    keys = (
        "continuous_kw",
        "starting_kva",
        "minimum_runtime_minutes",
        "minimum_off_minutes",
    )
    limits = [[_number(row.get(k)) for k in keys] for row in selected]
    if any(any(v is None or v < 0 for v in row) or row[0] <= 0 or row[1] <= 0 for row in limits):
        return None
    pump = [
        row
        for row, profile in zip(limits, selected, strict=True)
        if profile.get("load_type") == "main_pump"
    ]
    discharge_kw = _number(obs.get("maximum_discharge_kw"))
    inverter_kw = _number(energy.get("inverter_continuous_kw"))
    inverter_kva = _number(energy.get("inverter_peak_kva"))
    if (
        len(pump) != 1
        or pump[0][0] + 1e-5 < pump_demand_kw
        or any(v is None or v <= 0 for v in (discharge_kw, inverter_kw, inverter_kva))
    ):
        return None
    # Sum every required certified load, including the pivot and auxiliaries.
    power = sum(Decimal(str(row[0])) for row in limits)
    start = sum(Decimal(str(row[1])) for row in limits)
    if power > Decimal(str(min(discharge_kw, inverter_kw))) or start > Decimal(str(inverter_kva)):
        return None
    return {
        "source_mode": "battery_only",
        "hours": [h.isoformat().replace("+00:00", "Z") for h in hours],
        "required_total_power_kw": float(power),
        "required_starting_kva": float(start),
        "minimum_runtime_minutes": max(row[2] for row in limits),
        "minimum_off_minutes": max(minimum_well_rest_hours * 60, *(row[3] for row in limits)),
    }


def build_canonical_irrigation_capability_graph(
    *,
    tenant_id: str,
    project_id: str,
    field_id: str,
    season_id: str,
    well_capability: dict[str, Any] | Any,
    hydraulic_capability: dict[str, Any] | Any,
    machine_capability: dict[str, Any] | Any,
    sprinkler_capability: dict[str, Any] | Any,
    energy_capability: dict[str, Any] | Any,
    controller: dict[str, Any],
    required_energy_load_ids: list[str] | None = None,
    now: datetime | None = None,
) -> CanonicalIrrigationCapabilityGraph:
    """Build the weakest-link irrigation operating capability.

    Every source link must be verified, operationally eligible and carry a
    full SHA-256 digest. Any missing or blocked link blocks the whole graph.
    """
    now = now or datetime.now(UTC)
    source_errors: dict[str, list[str]] = {}

    def scoped(name: str, product: Any) -> dict[str, Any]:
        capability = _as_dict(product)
        owner_keys = (("tenant_id", tenant_id),)
        # Controller snapshots bind to a tenant and machine, not a project.
        if name != "controller":
            owner_keys += (("project_id", project_id),)
        reasons = [
            f"OWNER_{key.upper()}_MISMATCH_OR_MISSING"
            for key, expected in owner_keys
            if not isinstance(expected, str) or not expected or capability.get(key) != expected
        ]
        if reasons:
            # Do not let an unbound product influence diagnostics, evidence,
            # identifiers, quantities, energy windows or the graph digest.
            source_errors[name] = sorted(reasons)
            return {}
        return capability

    well = scoped("well", well_capability)
    hydraulic = scoped("hydraulic", hydraulic_capability)
    if hydraulic and hydraulic.get("product_version") != HYDRAULIC_PRODUCT_VERSION:
        source_errors["hydraulic"] = [HYDRAULIC_VERSION_MISMATCH]
        hydraulic = {}
    machine = scoped("machine", machine_capability)
    sprinkler = scoped("sprinkler", sprinkler_capability)
    energy = scoped("energy", energy_capability)
    energy_version = energy.get("product_version")
    if energy and energy_version not in SUPPORTED_ENERGY_VERSIONS:
        source_errors["energy"] = [ENERGY_VERSION_MISMATCH]
        energy = {}
    if energy and not battery_energy_evidence_current(
        energy.get("evidence"),
        tenant_id=tenant_id,
        project_id=project_id,
        energy_system_id=energy.get("energy_system_id"),
        now=now,
        product_version=energy_version,
    ):
        source_errors["energy"] = [BATTERY_OBSERVATION_EXPIRED]
        energy = {}
    if (
        energy
        and energy_version == STANDARD_ENERGY_VERSION
        and not battery_envelopes_within_budget(energy)
    ):
        source_errors["energy"] = ["battery_envelopes_exceed_budget"]
        energy = {}

    machine_id = str(machine.get("machine_id") or "")
    controller_input = scoped("controller", controller)
    if controller_input and (not machine_id or controller_input.get("machine_id") != machine_id):
        source_errors["controller"] = ["CONTROLLER_MACHINE_BINDING_MISMATCH_OR_MISSING"]
        controller_input = {}
    controller_state = _controller_state(controller_input, machine_id)
    links = {
        "well": _link_state("well", well),
        "hydraulic": _link_state("hydraulic", hydraulic),
        "machine": _link_state("machine", machine),
        "sprinkler": _link_state("sprinkler", sprinkler),
        "energy": _link_state("energy", energy),
        "controller": _link_state("controller", controller_state),
    }

    # Rejected sources contribute only the rejection reason.
    for name, reasons in source_errors.items():
        links[name]["blocking_reasons"] = reasons

    blockers: list[str] = []
    limitations: list[str] = []
    if (
        energy
        and (_number((energy.get("evidence") or {}).get("battery_horizon_ac_budget_kwh")) or 0) > 0
    ):
        blockers.append(f"GRAPH_ENERGY::{BATTERY_SHARED_ALLOCATION_REQUIRED}")
    for name in REQUIRED_LINKS:
        state = links[name]
        if state["state"] != "available":
            blockers.extend(f"{name.upper()}::{reason}" for reason in state["blocking_reasons"])

    # Cross-link identity integrity: a verified chain must refer to one asset path.
    well_id = str(well.get("well_id") or "")
    hydraulic_well_id = str(hydraulic.get("well_id") or "")
    hydraulic_target = str(hydraulic.get("target_asset_id") or "")
    sprinkler_machine = str(sprinkler.get("machine_id") or "")
    if hydraulic_well_id and well_id and hydraulic_well_id != well_id:
        blockers.append("GRAPH_IDENTITY::WELL_HYDRAULIC_MISMATCH")
    if hydraulic_target and machine_id and hydraulic_target != machine_id:
        blockers.append("GRAPH_IDENTITY::HYDRAULIC_MACHINE_MISMATCH")
    if sprinkler_machine and machine_id and sprinkler_machine != machine_id:
        blockers.append("GRAPH_IDENTITY::MACHINE_SPRINKLER_MISMATCH")

    source_flow = _number(well.get("maximum_flow_lps")) or 0.0
    hydraulic_flow = _number(hydraulic.get("maximum_deliverable_flow_lps")) or 0.0
    machine_flow = _number(machine.get("design_flow_lps"))
    # All three owners constrain the same path. Dropping an absent or zero
    # constraint would let the other owners authorize flow that is not proven.
    flow_limits = (source_flow, hydraulic_flow, machine_flow)
    maximum_flow = (
        min(flow_limits) if all(value is not None and value > 0 for value in flow_limits) else 0.0
    )
    if maximum_flow <= 0:
        blockers.append("GRAPH_CAPACITY::NO_DELIVERABLE_FLOW")

    machine_depth = _number(machine.get("maximum_daily_depth_mm")) or 0.0
    safe_event_depth = _number(sprinkler.get("maximum_safe_depth_mm_event")) or 0.0
    if machine_depth <= 0:
        blockers.append("GRAPH_CAPACITY::NO_MACHINE_APPLICATION_CAPACITY")
    if safe_event_depth <= 0:
        blockers.append("GRAPH_CAPACITY::NO_SAFE_EVENT_DEPTH")

    hydraulic_power_kw = _number(hydraulic.get("electrical_power_kw"))
    # Use the same published flow and specific energy precision as the hourly solver.
    specific_energy = _number(hydraulic.get("specific_energy_kwh_m3"))
    solver_power_kw = round(maximum_flow, 6) * round(specific_energy or 0.0, 8) * 3.6
    required_loads = set(str(item) for item in required_energy_load_ids or [])
    hourly_windows = _hourly_windows(
        energy=energy,
        hydraulic_power_kw=hydraulic_power_kw,
        solver_power_kw=solver_power_kw,
        required_load_ids=required_loads,
    )
    battery_planning = None
    if (
        energy
        and (_number((energy.get("evidence") or {}).get("battery_horizon_ac_budget_kwh")) or 0) > 0
    ):
        battery_planning = _battery_planning_evidence(
            energy,
            required_loads,
            max(hydraulic_power_kw or 0.0, solver_power_kw),
            _number(well.get("minimum_rest_hours")) or 0.0,
        )
    if not hourly_windows:
        blockers.append("GRAPH_ENERGY::NO_HOURLY_ENERGY_WINDOWS")
    elif not any(window["operational"] for window in hourly_windows) and battery_planning is None:
        blockers.append("GRAPH_ENERGY::NO_FEASIBLE_OPERATING_WINDOW")

    weakest_link = next(
        (name for name in REQUIRED_LINKS if links[name]["state"] != "available"), None
    )
    if weakest_link is None:
        ratios: list[tuple[str, float]] = []
        if source_flow > 0 and hydraulic_flow > 0:
            ratios.append(("hydraulic", hydraulic_flow / source_flow))
        if maximum_flow > 0 and machine_flow and machine_flow > 0:
            ratios.append(("machine", maximum_flow / machine_flow))
        runoff_factor = _number(sprinkler.get("runoff_safety_factor"))
        if runoff_factor is not None:
            ratios.append(("sprinkler", min(1.0, runoff_factor)))
        operational_share = (
            sum(1 for item in hourly_windows if item["operational"]) / len(hourly_windows)
            if hourly_windows
            else 0.0
        )
        ratios.append(("energy", operational_share))
        weakest_link = min(ratios, key=lambda item: item[1])[0] if ratios else None

    for capability in (well, hydraulic, machine, sprinkler, energy):
        limitations.extend(str(item) for item in capability.get("limitations") or [])

    evidence = {
        "well_capability_digest": well.get("capability_digest"),
        "hydraulic_capability_digest": hydraulic.get("capability_digest"),
        "hydraulic_product_version": hydraulic.get("product_version"),
        "machine_capability_digest": machine.get("capability_digest"),
        "sprinkler_capability_digest": sprinkler.get("capability_digest"),
        "energy_capability_digest": energy.get("capability_digest"),
        "energy_product_version": energy.get("product_version"),
        "battery_energy_evidence": {
            key: (energy.get("evidence") or {}).get(key)
            for key in (
                "battery_horizon_ac_budget_kwh",
                "battery_digest",
                "battery_observation",
                "battery_observation_digest",
            )
        },
        **({"shared_battery_planning": battery_planning} if battery_planning is not None else {}),
        "controller_capability_digest": controller_state.get("capability_digest"),
        "well_water_source_id": well.get("water_source_id"),
        "sprinkler_package_id": sprinkler.get("package_id"),
    }
    base = {
        "schema_version": SCHEMA_VERSION,
        "product_version": PRODUCT_VERSION,
        # مرساةٌ زمنيّة موحَّدة عبر المُنتِجين — بدونها لا يُقاس عمرُ القيمة.
        "generated_at": now.isoformat(),
        "effective_at": now.isoformat(),
        "tenant_id": tenant_id,
        "project_id": project_id,
        "field_id": field_id,
        "season_id": season_id,
        "well_id": well_id,
        "pump_id": str(hydraulic.get("pump_id") or ""),
        "machine_id": machine_id,
        "controller_id": str(controller_state.get("controller_id") or ""),
        "energy_system_id": str(energy.get("energy_system_id") or ""),
        "status": "verified" if not blockers else "blocked",
        "operational_eligible": not blockers,
        "weakest_link": weakest_link,
        "maximum_flow_lps": round(maximum_flow, 6),
        "maximum_daily_volume_m3": round(_number(well.get("maximum_daily_volume_m3")) or 0.0, 6),
        "remaining_daily_volume_m3": round(
            _number(well.get("remaining_daily_volume_m3")) or 0.0, 6
        ),
        "remaining_seasonal_volume_m3": (
            None
            if _number(well.get("remaining_seasonal_volume_m3")) is None
            else round(float(well["remaining_seasonal_volume_m3"]), 6)
        ),
        "terminal_pressure_bar": round(_number(hydraulic.get("terminal_pressure_bar")) or 0.0, 6),
        "maximum_daily_depth_mm": round(machine_depth, 6),
        "maximum_safe_depth_mm_event": round(
            min(machine_depth, safe_event_depth) if machine_depth and safe_event_depth else 0.0,
            6,
        ),
        "runoff_safety_factor": round(_number(sprinkler.get("runoff_safety_factor")) or 0.0, 6),
        "specific_energy_kwh_m3": None if specific_energy is None else round(specific_energy, 8),
        "minimum_rest_hours": round(_number(well.get("minimum_rest_hours")) or 0.0, 6),
        "required_energy_load_ids": sorted(required_loads),
        "hourly_operating_windows": hourly_windows,
        "controller_capabilities": {
            key: bool(value)
            for key, value in sorted(controller_state.get("capabilities", {}).items())
        },
        "link_states": [links[name] for name in REQUIRED_LINKS],
        "evidence": evidence,
        "limitations": sorted(set(limitations)),
        "blocking_reasons": sorted(set(blockers)),
    }
    return CanonicalIrrigationCapabilityGraph(**base, capability_digest=_digest(base))


def irrigation_capability_graph_blocker(
    graph: dict[str, Any], *, now: datetime | None = None
) -> str | None:
    """Reject saved graphs without versioned hydraulic and joint energy evidence."""
    if graph.get("status") != "verified" or graph.get("operational_eligible") is not True:
        return "canonical_irrigation_capability_graph_not_operational"
    evidence = graph.get("evidence")
    if graph.get("product_version") != PRODUCT_VERSION or not isinstance(evidence, dict):
        return HYDRAULIC_REQUALIFICATION_REQUIRED
    digest = evidence.get("hydraulic_capability_digest")
    if (
        evidence.get("hydraulic_product_version") != HYDRAULIC_PRODUCT_VERSION
        or not isinstance(digest, str)
        or len(digest) != 64
    ):
        return HYDRAULIC_REQUALIFICATION_REQUIRED
    energy_digest = evidence.get("energy_capability_digest")
    energy_version = evidence.get("energy_product_version")
    if (
        energy_version not in SUPPORTED_ENERGY_VERSIONS
        or not isinstance(energy_digest, str)
        or len(energy_digest) != 64
    ):
        return ENERGY_REQUALIFICATION_REQUIRED
    if not battery_energy_evidence_current(
        evidence.get("battery_energy_evidence"),
        tenant_id=graph.get("tenant_id"),
        project_id=graph.get("project_id"),
        energy_system_id=graph.get("energy_system_id"),
        now=now,
        product_version=energy_version,
    ):
        return BATTERY_OBSERVATION_EXPIRED
    # Until an owner-controlled joint plan is wired, the field graph cannot
    # reserve the shared physical battery balance. Offline planning stays possible.
    if evidence["battery_energy_evidence"]["battery_horizon_ac_budget_kwh"] > 0:
        return BATTERY_SHARED_ALLOCATION_REQUIRED
    return None


def irrigation_capability_graph_to_mpc_constraints(
    graph: CanonicalIrrigationCapabilityGraph | dict[str, Any],
) -> dict[str, Any]:
    """Expose the single governed engineering boundary to irrigation MPC."""
    data = graph.to_dict() if isinstance(graph, CanonicalIrrigationCapabilityGraph) else graph
    reason = irrigation_capability_graph_blocker(data)
    if reason:
        mismatches = {
            HYDRAULIC_REQUALIFICATION_REQUIRED: HYDRAULIC_VERSION_MISMATCH,
            ENERGY_REQUALIFICATION_REQUIRED: ENERGY_VERSION_MISMATCH,
        }
        return {
            "status": "blocked",
            "reason": reason,
            "weakest_link": data.get("weakest_link"),
            "blocking_reasons": (
                [mismatches[reason]]
                if reason in mismatches
                else list(data.get("blocking_reasons") or ["unknown"])
            ),
            "irrigation_capability_digest": data.get("capability_digest"),
        }
    return {
        "status": "available",
        "well_id": data["well_id"],
        "pump_id": data["pump_id"],
        "machine_id": data["machine_id"],
        "controller_id": data["controller_id"],
        "energy_system_id": data["energy_system_id"],
        "maximum_flow_lps": data["maximum_flow_lps"],
        "remaining_daily_volume_m3": data["remaining_daily_volume_m3"],
        "remaining_seasonal_volume_m3": data["remaining_seasonal_volume_m3"],
        "maximum_daily_depth_mm": data["maximum_daily_depth_mm"],
        "maximum_safe_depth_mm_event": data["maximum_safe_depth_mm_event"],
        "minimum_rest_hours": data["minimum_rest_hours"],
        "terminal_pressure_bar": data["terminal_pressure_bar"],
        "specific_energy_kwh_m3": data["specific_energy_kwh_m3"],
        "required_energy_load_ids": list(data.get("required_energy_load_ids") or []),
        "hourly_operating_windows": [
            item for item in data["hourly_operating_windows"] if item.get("operational")
        ],
        "weakest_link": data["weakest_link"],
        "irrigation_capability_digest": data["capability_digest"],
    }


def shared_battery_graph_candidate(graph: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Only the allocation-only blocker may be deferred to the held-plan reader.

    The persisted graph itself remains blocked and never grants dispatch eligibility.
    """
    evidence = graph.get("evidence")
    if (
        graph.get("status") != "blocked"
        or graph.get("operational_eligible") is not False
        or graph.get("blocking_reasons") != [f"GRAPH_ENERGY::{BATTERY_SHARED_ALLOCATION_REQUIRED}"]
        or graph.get("product_version") != PRODUCT_VERSION
        or not isinstance(evidence, dict)
        or evidence.get("hydraulic_product_version") != HYDRAULIC_PRODUCT_VERSION
        or evidence.get("energy_product_version") != ENERGY_PRODUCT_VERSION
        or not all(
            _hex_digest(evidence.get(key))
            for key in ("hydraulic_capability_digest", "energy_capability_digest")
        )
        or not _hex_digest(graph.get("capability_digest"))
        or not isinstance(evidence.get("shared_battery_planning"), dict)
        or not isinstance(evidence.get("battery_energy_evidence"), dict)
        or (_number(evidence["battery_energy_evidence"].get("battery_horizon_ac_budget_kwh")) or 0)
        <= 0
    ):
        return False
    # The orchestrator adds an alias for the original digest; exclude just that alias.
    if (
        "irrigation_capability_digest" in graph
        and graph["irrigation_capability_digest"] != graph["capability_digest"]
    ):
        return False
    if graph["capability_digest"] != _digest(
        {
            k: v
            for k, v in graph.items()
            if k not in ("capability_digest", "irrigation_capability_digest")
        }
    ):
        return False
    return battery_energy_evidence_current(
        evidence["battery_energy_evidence"],
        tenant_id=graph.get("tenant_id"),
        project_id=graph.get("project_id"),
        energy_system_id=graph.get("energy_system_id"),
        now=now,
    )


def shared_battery_mpc_constraints(
    graph: dict[str, Any],
    receipt: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Join a verified owner-read reservation to this graph for recommendation only.

    The caller must read the receipt in the server-owned transaction. This pure
    adapter checks consistency; it cannot grant, reserve, or authenticate energy.
    """
    now = now or datetime.now(UTC)
    if not shared_battery_graph_candidate(graph, now=now) or not isinstance(receipt, dict):
        return None
    evidence = graph["evidence"]
    physical = evidence["shared_battery_planning"]
    battery = evidence["battery_energy_evidence"]
    obs = battery.get("battery_observation") or {}
    scope = {
        k: graph.get(k)
        for k in (
            "tenant_id",
            "project_id",
            "field_id",
            "season_id",
            "energy_system_id",
        )
    }
    scope.update(
        {
            "battery_id": obs.get("battery_id"),
            "energy_capability_digest": evidence.get("energy_capability_digest"),
            "battery_observation_digest": battery.get("battery_observation_digest"),
        }
    )
    if (
        not all(isinstance(v, str) and v for v in scope.values())
        or any(receipt.get(k) != v for k, v in scope.items())
        or receipt.get("status") != "held"
        or receipt.get("execution_allowed") is not False
        or not all(_hex_digest(receipt.get(k)) for k in ("reservation_digest", "plan_digest"))
    ):
        return None
    valid_until = receipt.get("valid_until")
    try:
        expiry = (
            datetime.fromisoformat(valid_until) if isinstance(valid_until, str) else valid_until
        )
        observed_until = datetime.fromisoformat(obs["valid_until"])
        observed_at = datetime.fromisoformat(obs["observed_at"])
        max_age = _number(obs.get("maximum_age_seconds"))
        if (
            not isinstance(expiry, datetime)
            or expiry.tzinfo is None
            or expiry <= now
            or observed_until.tzinfo is None
            or observed_at.tzinfo is None
            or max_age is None
            or max_age <= 0
            or expiry > min(observed_until, observed_at + timedelta(seconds=max_age))
        ):
            return None
    except (ValueError, OverflowError, KeyError, TypeError):
        return None
    reserved = _number(receipt.get("reserved_kwh"))
    budget = _number(battery.get("battery_horizon_ac_budget_kwh"))
    total_kw = _number(physical.get("required_total_power_kw"))
    start_kva = _number(physical.get("required_starting_kva"))
    min_runtime = _number(physical.get("minimum_runtime_minutes"))
    min_off = _number(physical.get("minimum_off_minutes"))
    required = graph.get("required_energy_load_ids")
    grants = receipt.get("actions")
    if (
        reserved is None
        or budget is None
        or not 0 < reserved <= budget
        or total_kw is None
        or total_kw <= 0
        or start_kva is None
        or start_kva <= 0
        or min_runtime is None
        or not 0 <= min_runtime <= 60
        or min_off is None
        or min_off < 0
        or physical.get("source_mode") != "battery_only"
        or not isinstance(required, list)
        or not required
        or not isinstance(grants, list)
        or not 1 <= len(grants) <= 24
    ):
        return None
    allowed_hours = {_strict_hour(h) for h in physical.get("hours", [])}
    if not allowed_hours or None in allowed_hours:
        return None
    by_hour = {}
    all_hours = {}
    seen_requests = set()
    charged = Decimal(0)
    selected_charge = Decimal(0)
    for grant in grants:
        if not isinstance(grant, dict):
            return None
        hour = _strict_hour(grant.get("hour"))
        runtime = grant.get("runtime_minutes")
        available = _number(grant.get("battery_energy_kwh"))
        power = _number(grant.get("expected_total_power_kw"))
        request_id = grant.get("request_id")
        if (
            hour is None
            or hour not in allowed_hours
            or hour < now
            or hour in all_hours
            or not isinstance(request_id, str)
            or not request_id
            or request_id in seen_requests
            or grant.get("field_id") != graph["field_id"]
            or grant.get("season_id") != graph["season_id"]
            or not isinstance(grant.get("required_load_ids"), list)
            or not grant["required_load_ids"]
            or not all(isinstance(load, str) and load for load in grant["required_load_ids"])
            or len(set(grant["required_load_ids"])) != len(grant["required_load_ids"])
            or type(runtime) is not int
            or not 1 <= runtime <= 60
            or hour + timedelta(minutes=runtime) > expiry
            or available is None
            or available <= 0
            or power is None
            or power <= 0
        ):
            return None
        # The owner's rounded-up energy grant must cover every certified load for
        # the reserved runtime; never count just hydraulic pump consumption.
        cost = (Decimal(str(power)) * runtime / 60).quantize(
            Decimal("0.000001"), rounding=ROUND_CEILING
        )
        if Decimal(str(available)) != cost:
            return None
        charged += cost
        all_hours[hour] = runtime
        seen_requests.add(request_id)
        # Another pivot in the same owner-held plan contributes to total cost,
        # but never becomes eligible in this machine's MPC.
        if sorted(grant["required_load_ids"]) == sorted(required):
            if runtime < max(1, min_runtime) or power != total_kw:
                return None
            selected_charge += cost
            by_hour[hour] = {
                "hour": hour.isoformat().replace("+00:00", "Z"),
                "runtime_minutes": runtime,
                "battery_energy_kwh": available,
                "request_id": request_id,
            }
    if charged != Decimal(str(reserved)) or not by_hour:
        return None
    # The owner's replay verifies all certified shared pump off-times. Also
    # enforce this machine's certified off-time conservatively across the grants.
    for before, after in pairwise(sorted(all_hours)):
        if (after - before).total_seconds() / 60 < all_hours[before] + min_off:
            return None
    ordered = sorted(by_hour)
    allocation = {
        **scope,
        "valid_until": expiry.astimezone(UTC).isoformat(),
        "reserved_kwh": float(selected_charge),
        "plan_reserved_kwh": reserved,
        "reservation_digest": receipt["reservation_digest"],
        "plan_digest": receipt["plan_digest"],
        "graph_digest": graph["capability_digest"],
        "required_total_power_kw": total_kw,
        "required_starting_kva": start_kva,
        "minimum_runtime_minutes": min_runtime,
        "minimum_off_minutes": min_off,
        "required_load_ids": sorted(required),
        "actions": [by_hour[h] for h in ordered],
    }
    allocation["allocation_digest"] = _digest(allocation)
    windows = []
    for window in graph.get("hourly_operating_windows") or []:
        hour = _strict_hour(window.get("hour"))
        if hour not in allowed_hours:
            return None
        grant = by_hour.get(hour)
        # Denied hours retain their weather demand but provide no power.
        windows.append(
            {
                **window,
                "operational": grant is not None,
                "permitted_load_ids": sorted(required) if grant else [],
                "maximum_available_power_kw": total_kw if grant else 0.0,
                "maximum_starting_kva": start_kva if grant else 0.0,
                "reason_codes": [] if grant else ["BATTERY_HOUR_NOT_RESERVED"],
            }
        )
    if sorted(_strict_hour(w["hour"]) for w in windows) != sorted(allowed_hours):
        return None
    # Give the solver a derived view while preserving the persisted graph and its digest.
    # Every returned schedule remains recommendation-only.
    return {
        **graph,
        "status": "available",
        "operational_eligible": False,
        "execution_allowed": False,
        "recommendation_only": True,
        "irrigation_capability_digest": graph["capability_digest"],
        "hourly_operating_windows": windows,
        "shared_battery_allocation": allocation,
    }
