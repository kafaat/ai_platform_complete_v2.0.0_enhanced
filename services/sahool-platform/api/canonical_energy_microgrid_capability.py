"""M2.7 canonical agricultural microgrid capability.

This module converts governed PV, inverter, battery, generator/grid and load
facts into deterministic hourly energy envelopes.  It is recommendation-only:
it does not dispatch equipment or mutate battery state.
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from functools import cache
from typing import Any

SCHEMA_VERSION = "canonical_energy_microgrid_capability.v1"
STANDARD_PRODUCT_VERSION = "energy-microgrid-capability/1.2.0"
PRODUCT_VERSION = "energy-microgrid-capability/1.3.0"
SUPPORTED_PRODUCT_VERSIONS = (STANDARD_PRODUCT_VERSION, PRODUCT_VERSION)
BATTERY_OBSERVATION_EXPIRED = "battery_energy_observation_requalification_required"
BATTERY_SHARED_ALLOCATION_REQUIRED = "battery_shared_allocation_required"
ENERGY_REQUALIFICATION_REQUIRED = "canonical_energy_capability_requalification_required"
ENERGY_VERSION_MISMATCH = "energy_capability_product_version_mismatch"


def _digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _floor_capacity(value: float) -> float:
    """Publish nonnegative capacity at six decimals without rounding supply up."""
    return int(Decimal(str(value)) * 1_000_000) / 1_000_000


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class HourlyEnergyEnvelope:
    hour: str
    pv_available_kw: float
    battery_soc_percent: float
    battery_charge_limit_kw: float
    battery_discharge_limit_kw: float
    generator_available_kw: float
    grid_available_kw: float
    maximum_continuous_load_kw: float
    maximum_starting_kva: float
    permitted_load_ids: list[str]
    blocked_loads: list[dict[str, str]]
    energy_cost_per_kwh: float
    renewable_fraction: float


@dataclass(frozen=True)
class CanonicalEnergyMicrogridCapability:
    schema_version: str
    product_version: str
    tenant_id: str
    project_id: str
    energy_system_id: str
    status: str
    operational_eligible: bool
    battery_chemistry: str | None
    battery_soc_percent: float
    battery_state_of_health_percent: float | None
    reserve_soc_percent: float
    inverter_continuous_kw: float
    inverter_peak_kva: float
    hourly_envelopes: list[dict[str, Any]]
    evidence: dict[str, Any]
    limitations: list[str]
    blocking_reasons: list[str]
    capability_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pv_power_kw(
    *,
    irradiance_w_m2: float,
    ambient_temp_c: float,
    pv_capacity_kwp: float,
    system_derate: float,
    temperature_coefficient_per_c: float,
) -> float:
    """Estimate AC PV power using a conservative nameplate model.

    Cell temperature is approximated as ambient + 20 C at 1000 W/m2.  The
    result is capped at nameplate and never negative.
    """
    irradiance_ratio = _clamp(irradiance_w_m2 / 1000.0, 0.0, 1.2)
    cell_temp_c = ambient_temp_c + 20.0 * irradiance_ratio
    temperature_factor = 1.0 + temperature_coefficient_per_c * (cell_temp_c - 25.0)
    dc_kw = pv_capacity_kwp * irradiance_ratio * max(0.0, temperature_factor)
    return max(0.0, min(pv_capacity_kwp, dc_kw * system_derate))


def _load_start_kva(load: dict[str, Any]) -> float | None:
    explicit = _num(load.get("starting_kva"))
    if explicit is not None:
        return explicit
    rated_kw = _num(load.get("rated_kw"))
    power_factor = _num(load.get("power_factor"))
    multiplier = _num(load.get("starting_multiplier"))
    if rated_kw is None or rated_kw <= 0 or power_factor is None or not (0 < power_factor <= 1):
        return None
    method = str(load.get("start_method") or "direct_on_line")
    default_multiplier = {
        "vfd": 1.15,
        "soft_starter": 2.5,
        "star_delta": 3.5,
        "direct_on_line": 6.0,
    }.get(method, 6.0)
    return rated_kw * (multiplier or default_multiplier) / power_factor


def energy_load_set_digest(loads: list[dict[str, Any]]) -> str:
    """Bind the entire competing set, including the asset behind each load ID."""
    return _digest(sorted(_digest(load) for load in loads))


def _strict_instant(value: Any) -> datetime | None:
    """Owner telemetry must carry a real UTC offset; never infer a timezone."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(UTC) if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _observation_current(observation: Any, now: datetime) -> bool:
    if not isinstance(observation, dict) or now.tzinfo is None:
        return False
    observed = _strict_instant(observation.get("observed_at"))
    until = _strict_instant(observation.get("valid_until"))
    age_limit = _num(observation.get("maximum_age_seconds"))
    return bool(
        observed is not None
        and until is not None
        and age_limit is not None
        and age_limit > 0
        and observed <= now < until
        and 0 < (until - observed).total_seconds() <= age_limit
    )


def battery_energy_evidence_current(
    evidence: Any,
    *,
    tenant_id: Any,
    project_id: Any,
    energy_system_id: Any,
    now: datetime | None = None,
    product_version: str = PRODUCT_VERSION,
) -> bool:
    """Require explicit zero for standard energy and revalidate any shared evidence."""
    if not isinstance(evidence, dict):
        return False
    budget = _num(evidence.get("battery_horizon_ac_budget_kwh"))
    if budget is None or budget < 0 or product_version not in SUPPORTED_PRODUCT_VERSIONS:
        return False
    if budget == 0:
        return True
    if product_version != PRODUCT_VERSION:
        return False
    obs = evidence.get("battery_observation")
    if not isinstance(obs, dict):
        return False
    digest = obs.get("evidence_digest")
    soc = _num(obs.get("soc_percent"))
    reserve = _num(obs.get("reserve_soc_percent"))
    health = _num(obs.get("state_of_health_percent"))
    capacity = _num(obs.get("effective_dc_capacity_kwh"))
    usable = _num(obs.get("usable_energy_kwh"))
    efficiency = _num(obs.get("dc_to_ac_discharge_efficiency"))
    discharge = _num(obs.get("maximum_discharge_kw"))
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
        or any(
            not isinstance(key, str) or not key.strip()
            for key in (tenant_id, project_id, energy_system_id)
        )
        or soc is None
        or reserve is None
        or not 0 <= reserve < soc <= 100
        or health is None
        or not 70 <= health <= 100
        or capacity is None
        or capacity <= 0
        or usable is None
        or usable < budget
        or efficiency is None
        or not 0 < efficiency <= 1
        or discharge is None
        or discharge <= 0
        or Decimal(str(budget))
        > Decimal(str(capacity))
        * Decimal(str(efficiency))
        * (Decimal(str(soc)) - Decimal(str(reserve)))
        / 100
    ):
        return False
    return bool(
        _observation_current(obs, now or datetime.now(UTC))
        and obs.get("tenant_id") == tenant_id
        and obs.get("project_id") == project_id
        and obs.get("energy_system_id") == energy_system_id
        and isinstance(obs.get("battery_id"), str)
        and obs["battery_id"]
        and obs.get("evidence_digest") == evidence.get("battery_digest")
        and obs.get("available_discharge_energy_kwh") == budget
        and evidence.get("battery_observation_digest") == _digest(obs)
    )


def battery_envelopes_within_budget(payload: dict[str, Any]) -> bool:
    evidence = payload.get("evidence")
    if not isinstance(evidence, dict):
        return False
    budget = _num(evidence.get("battery_horizon_ac_budget_kwh"))
    if budget is None or budget < 0:
        return False
    remaining = Decimal(str(budget))
    previous = None
    observation = evidence.get("battery_observation")
    ceiling = _num(observation.get("maximum_discharge_kw")) if isinstance(observation, dict) else 0
    windows = payload.get("hourly_envelopes")
    if not isinstance(windows, list) or not windows:
        return False
    for window in windows:
        if not isinstance(window, dict):
            return False
        hour = _strict_instant(window.get("hour"))
        power = _num(window.get("battery_discharge_limit_kw"))
        if (
            hour is None
            or (previous is not None and hour - previous < timedelta(hours=1))
            or power is None
            or power < 0
            or ceiling is None
            or power > ceiling
        ):
            return False
        remaining -= Decimal(str(power))
        if remaining < 0:
            return False
        previous = hour
    return True


def _governed_load_profiles(
    loads: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """Derive operational profiles from current owner records, not saved payloads."""
    blockers: list[str] = []
    governed_loads: list[dict[str, Any]] = []
    for load in loads:
        load_id = str(load.get("load_id") or load.get("id") or "")
        rated_kw = _num(load.get("rated_kw"))
        measured_kw = _num(load.get("measured_kw"))
        # A reading without a freshness contract cannot reduce the certified demand.
        continuous_kw = max(rated_kw or 0.0, measured_kw or 0.0)
        start_kva = _load_start_kva(load)
        if (
            not load_id
            or rated_kw is None
            or rated_kw <= 0
            or (load.get("measured_kw") is not None and (measured_kw is None or measured_kw <= 0))
            or start_kva is None
            or start_kva <= 0
            or str(load.get("certification_status") or "") != "certified"
        ):
            blockers.append("CERTIFIED_LOAD_PROFILE_REQUIRED")
            continue
        governed_loads.append(
            {
                "load_id": load_id,
                "load_type": str(load.get("load_type") or "other"),
                "continuous_kw": continuous_kw,
                "starting_kva": start_kva,
                "minimum_runtime_minutes": _num(load.get("minimum_runtime_minutes")),
                "minimum_off_minutes": _num(load.get("minimum_off_minutes")),
                "priority": int(load.get("priority") or 99),
                "interruptible": bool(load.get("interruptible", False)),
                "evidence_digest": load.get("evidence_digest"),
            }
        )

    profiles = {
        item["load_id"]: {
            key: item[key]
            for key in (
                "load_type",
                "continuous_kw",
                "starting_kva",
                "minimum_runtime_minutes",
                "minimum_off_minutes",
            )
        }
        for item in governed_loads
    }
    if len(profiles) != len(governed_loads):
        blockers.append("DUPLICATE_LOAD_ID")

    return governed_loads, profiles, blockers


def _standard_load_profiles(profiles: dict[str, Any]) -> dict[str, Any]:
    return {
        load_id: {"load_type": profile["load_type"], "continuous_kw": profile["continuous_kw"]}
        for load_id, profile in profiles.items()
    }


def energy_matches_loads(
    payload: dict[str, Any], loads: list[dict[str, Any]], *, now: datetime | None = None
) -> bool:
    """Reject obsolete envelopes, changed profiles and edits to saved windows."""
    evidence = payload.get("evidence")
    version = payload.get("product_version")
    try:
        _, current_profiles, load_blockers = _governed_load_profiles(loads)
    except (AttributeError, ArithmeticError, TypeError, ValueError):
        return False
    if version == STANDARD_PRODUCT_VERSION:
        current_profiles = _standard_load_profiles(current_profiles)
    return (
        not load_blockers
        and isinstance(evidence, dict)
        and battery_energy_evidence_current(
            evidence,
            tenant_id=payload.get("tenant_id"),
            project_id=payload.get("project_id"),
            energy_system_id=payload.get("energy_system_id"),
            now=now,
            product_version=version,
        )
        and battery_envelopes_within_budget(payload)
        and evidence.get("load_set_digest") == energy_load_set_digest(loads)
        and evidence.get("load_profiles") == current_profiles
        and payload.get("capability_digest")
        == _digest({k: v for k, v in payload.items() if k != "capability_digest"})
    )


def build_canonical_energy_microgrid_capability(
    *,
    tenant_id: str,
    project_id: str,
    system: dict[str, Any],
    battery: dict[str, Any] | None,
    generator: dict[str, Any] | None,
    grid: dict[str, Any] | None,
    loads: list[dict[str, Any]],
    weather_hours: list[dict[str, Any]],
    now: datetime | None = None,
) -> CanonicalEnergyMicrogridCapability | dict[str, Any]:
    """Build governed hourly energy feasibility for irrigation assets."""
    now = now or datetime.now(UTC)
    system_id = str(system.get("energy_system_id") or system.get("id") or "")
    if not system_id or str(system.get("certification_status") or "") != "certified":
        return {"status": "blocked", "reason": "certified_energy_system_required"}
    if system.get("quality") not in {"field_validated", "certified"}:
        return {"status": "blocked", "reason": "field_validated_energy_system_required"}

    pv_kwp = _num(system.get("pv_capacity_kwp")) or 0.0
    inverter_kw = _num(system.get("inverter_continuous_kw"))
    inverter_peak_kva = _num(system.get("inverter_peak_kva"))
    derate = _num(system.get("pv_system_derate"))
    temp_coeff = _num(system.get("pv_temperature_coefficient_per_c"))
    if (
        inverter_kw is None
        or inverter_kw <= 0
        or inverter_peak_kva is None
        or inverter_peak_kva <= 0
    ):
        return {"status": "blocked", "reason": "certified_inverter_limits_required"}
    derate = derate if derate is not None else 0.82
    temp_coeff = temp_coeff if temp_coeff is not None else -0.004
    if not (0 < derate <= 1) or not (-0.02 <= temp_coeff <= 0):
        return {"status": "blocked", "reason": "invalid_pv_model_parameters"}

    blockers: list[str] = []
    limitations: list[str] = []

    # Battery is optional for direct-solar or grid/generator systems.
    battery_soc = 0.0
    reserve_soc = 0.0
    battery_soh: float | None = None
    battery_chemistry: str | None = None
    battery_discharge_kw = 0.0
    battery_charge_kw = 0.0
    battery_budget_units = 0
    battery_evidence_digest = None
    battery_observation = None
    if battery:
        battery_chemistry = str(battery.get("chemistry") or "") or None
        battery_soc_value = _num(battery.get("soc_percent"))
        reserve = _num(battery.get("emergency_reserve_percent"))
        minimum_soc = _num(battery.get("minimum_soc_percent"))
        battery_soh = _num(battery.get("state_of_health_percent"))
        battery_discharge = _num(battery.get("maximum_discharge_kw"))
        battery_charge = _num(battery.get("maximum_charge_kw"))
        battery_usable = _num(battery.get("usable_energy_kwh"))
        if any(
            v is None
            for v in (
                battery_soc_value,
                reserve,
                minimum_soc,
                battery_discharge,
                battery_charge,
                battery_usable,
            )
        ):
            blockers.append("COMPLETE_BATTERY_LIMITS_REQUIRED")
        else:
            battery_soc = _clamp(battery_soc_value, 0.0, 100.0)
            reserve_soc = max(reserve, minimum_soc)
            battery_discharge_kw = max(0.0, battery_discharge)
            battery_charge_kw = max(0.0, battery_charge)
            # Nameplate usable capacity is not the energy presently deliverable on the AC
            # bus above the protected reserve. Only a certified owner observation may supply
            # that separate quantity, inclusive of conversion losses. Missing evidence does
            # not make independent PV/grid/generator capacity unavailable.
            available_ac = _num(battery.get("available_discharge_energy_kwh"))
            digest = battery.get("evidence_digest")
            effective_capacity = _num(battery.get("effective_dc_capacity_kwh"))
            efficiency = _num(battery.get("dc_to_ac_discharge_efficiency"))
            age_limit = _num(system.get("maximum_battery_reading_age_seconds"))
            observed = _strict_instant(battery.get("observed_at"))
            until = _strict_instant(battery.get("valid_until"))
            identity = system.get("battery_id")
            observation = {
                "tenant_id": battery.get("tenant_id"),
                "project_id": battery.get("project_id"),
                "energy_system_id": battery.get("energy_system_id"),
                "battery_id": battery.get("battery_id"),
                "observed_at": observed.isoformat() if observed else None,
                "valid_until": until.isoformat() if until else None,
                "maximum_age_seconds": age_limit,
                "evidence_digest": digest,
                "effective_dc_capacity_kwh": effective_capacity,
                "usable_energy_kwh": battery_usable,
                "dc_to_ac_discharge_efficiency": efficiency,
                "soc_percent": battery_soc_value,
                "reserve_soc_percent": reserve_soc,
                "state_of_health_percent": battery_soh,
                "available_discharge_energy_kwh": available_ac,
                "maximum_discharge_kw": battery_discharge_kw,
            }
            # The owner supplies effective DC capacity (already derated for health)
            # and conversion efficiency; use them only to bound, never infer, AC energy.
            if (
                battery.get("certification_status") == "certified"
                and isinstance(digest, str)
                and len(digest) == 64
                and all(c in "0123456789abcdef" for c in digest)
                and 0 <= battery_soc_value <= 100
                and 0 <= reserve <= 100
                and 0 <= minimum_soc <= 100
                and available_ac is not None
                and 0 <= available_ac <= battery_usable
                and battery_soc > reserve_soc
                and isinstance(identity, str)
                and bool(identity.strip())
                and observation["battery_id"] == identity
                and observation["tenant_id"] == tenant_id
                and observation["project_id"] == project_id
                and observation["energy_system_id"] == system_id
                and _observation_current(observation, now)
                and effective_capacity is not None
                and effective_capacity > 0
                and efficiency is not None
                and 0 < efficiency <= 1
                and battery_soh is not None
                and 70 <= battery_soh <= 100
                and battery_discharge_kw > 0
                and Decimal(str(available_ac))
                <= (
                    Decimal(str(effective_capacity))
                    * Decimal(str(efficiency))
                    * (Decimal(str(battery_soc_value)) - Decimal(str(reserve_soc)))
                    / 100
                )
            ):
                # One-hour tranches, floored to the published six-decimal precision.
                battery_budget_units = int(Decimal(str(available_ac)) * 1_000_000)
                observation["available_discharge_energy_kwh"] = battery_budget_units / 1_000_000
                battery_observation = observation
            elif battery_discharge_kw > 0 and battery_soc > reserve_soc:
                limitations.append(
                    "battery discharge unavailable; certified AC energy above reserve required"
                )
        if str(battery.get("bms_status") or "") not in {"normal", "ready"}:
            blockers.append("BATTERY_BMS_NOT_READY")
        temperature_c = _num(battery.get("temperature_c"))
        if temperature_c is None:
            blockers.append("BATTERY_TEMPERATURE_REQUIRED")
        elif temperature_c < 0 or temperature_c > 45:
            blockers.append("BATTERY_TEMPERATURE_OUT_OF_RANGE")
        if battery_soh is not None and battery_soh < 70:
            blockers.append("BATTERY_STATE_OF_HEALTH_TOO_LOW")
        if battery_soc <= reserve_soc:
            battery_discharge_kw = 0.0
            battery_budget_units = 0
            battery_observation = None
            limitations.append("battery reserve protected; discharge unavailable")
        battery_evidence_digest = battery.get("evidence_digest")

    generator_kw = 0.0
    generator_kva = 0.0
    generator_cost = 0.0
    generator_digest = None
    if generator and generator.get("available"):
        generator_kw = max(0.0, _num(generator.get("continuous_kw")) or 0.0)
        generator_kva = max(0.0, _num(generator.get("starting_kva")) or 0.0)
        generator_cost = max(0.0, _num(generator.get("energy_cost_per_kwh")) or 0.0)
        generator_digest = generator.get("evidence_digest")
        if str(generator.get("certification_status") or "") != "certified":
            blockers.append("CERTIFIED_GENERATOR_REQUIRED")

    grid_kw = 0.0
    grid_kva = 0.0
    grid_cost = 0.0
    grid_digest = None
    if grid and grid.get("available"):
        grid_kw = max(0.0, _num(grid.get("contracted_kw")) or 0.0)
        grid_kva = max(0.0, _num(grid.get("starting_kva")) or grid_kw)
        grid_cost = max(0.0, _num(grid.get("energy_cost_per_kwh")) or 0.0)
        grid_digest = grid.get("evidence_digest")
        voltage_ok = bool(grid.get("voltage_within_limits"))
        frequency_ok = bool(grid.get("frequency_within_limits"))
        if not voltage_ok:
            blockers.append("GRID_VOLTAGE_OUT_OF_RANGE")
        if not frequency_ok:
            blockers.append("GRID_FREQUENCY_OUT_OF_RANGE")

    governed_loads, profiles, load_blockers = _governed_load_profiles(loads)
    blockers.extend(load_blockers)

    if not weather_hours:
        blockers.append("HOURLY_SOLAR_FORECAST_REQUIRED")

    envelopes: list[dict[str, Any]] = []
    remaining_battery_units = battery_budget_units
    previous_hour: datetime | None = None
    for weather in weather_hours:
        hour_dt = _parse_time(weather.get("hour"))
        irradiance = _num(weather.get("solar_radiation_w_m2"))
        ambient = _num(weather.get("temperature_c"))
        if hour_dt is None or irradiance is None or irradiance < 0 or ambient is None:
            blockers.append("COMPLETE_HOURLY_SOLAR_FORECAST_REQUIRED")
            continue
        if weather.get("quality") not in {
            "forecast",
            "measured",
            "field_validated",
            "certified",
        }:
            blockers.append("GOVERNED_WEATHER_FORECAST_REQUIRED")
            continue

        if previous_hour is not None and hour_dt - previous_hour < timedelta(hours=1):
            blockers.append("NON_OVERLAPPING_ORDERED_ENERGY_HOURS_REQUIRED")
            continue
        previous_hour = hour_dt

        pv_available = _pv_power_kw(
            irradiance_w_m2=irradiance,
            ambient_temp_c=ambient,
            pv_capacity_kwp=pv_kwp,
            system_derate=derate,
            temperature_coefficient_per_c=temp_coeff,
        )
        # The inverter is the AC bottleneck. Grid/generator are independent AC inputs.
        # Reserve the maximum possible battery draw for the whole hour, not just a
        # projected pump run. The same product cannot offer its initial battery
        # energy repeatedly in successive windows. No forecast recharge is credited.
        # This is a conservative envelope, not a reservation or dispatch.
        discharge_headroom = max(0.0, min(battery_discharge_kw, inverter_kw - pv_available))
        hour_battery_units = min(
            remaining_battery_units, int(Decimal(str(discharge_headroom)) * 1_000_000)
        )
        remaining_battery_units -= hour_battery_units
        hour_battery_kw = hour_battery_units / 1_000_000
        renewable_continuous_kw = min(inverter_kw, pv_available + hour_battery_kw)
        maximum_continuous_kw = renewable_continuous_kw + generator_kw + grid_kw
        maximum_start_kva = max(inverter_peak_kva, generator_kva, grid_kva)

        permitted: list[str] = []
        blocked: list[dict[str, str]] = []
        # The graph consumes the permitted set together, not as individual alternatives.
        allocated_kw = 0.0
        allocated_start_kva = 0.0
        for load in sorted(governed_loads, key=lambda item: (item["priority"], item["load_id"])):
            if allocated_kw + load["continuous_kw"] > maximum_continuous_kw + 1e-9:
                blocked.append(
                    {
                        "load_id": load["load_id"],
                        "reason": "CONTINUOUS_POWER_LIMIT_EXCEEDED",
                    }
                )
            elif allocated_start_kva + load["starting_kva"] > maximum_start_kva + 1e-9:
                blocked.append(
                    {
                        "load_id": load["load_id"],
                        "reason": "STARTING_KVA_LIMIT_EXCEEDED",
                    }
                )
            else:
                permitted.append(load["load_id"])
                allocated_kw += load["continuous_kw"]
                allocated_start_kva += load["starting_kva"]

        nonrenewable_kw = generator_kw + grid_kw
        renewable_fraction = (
            min(1.0, renewable_continuous_kw / maximum_continuous_kw)
            if maximum_continuous_kw > 0
            else 0.0
        )
        weighted_cost = 0.0
        if nonrenewable_kw > 0:
            weighted_cost = (generator_kw * generator_cost + grid_kw * grid_cost) / nonrenewable_kw

        envelope = HourlyEnergyEnvelope(
            hour=hour_dt.isoformat().replace("+00:00", "Z"),
            pv_available_kw=_floor_capacity(pv_available),
            battery_soc_percent=round(battery_soc, 6),
            battery_charge_limit_kw=_floor_capacity(battery_charge_kw),
            battery_discharge_limit_kw=hour_battery_kw,
            generator_available_kw=_floor_capacity(generator_kw),
            grid_available_kw=_floor_capacity(grid_kw),
            maximum_continuous_load_kw=_floor_capacity(maximum_continuous_kw),
            maximum_starting_kva=_floor_capacity(maximum_start_kva),
            permitted_load_ids=permitted,
            blocked_loads=blocked,
            energy_cost_per_kwh=round(weighted_cost, 6),
            renewable_fraction=round(renewable_fraction, 6),
        )
        envelopes.append(asdict(envelope))

    if not envelopes:
        blockers.append("NO_VALID_HOURLY_ENERGY_ENVELOPES")

    # Standard sources retain their 1.2 product and its published profile shape.
    version = PRODUCT_VERSION if battery_budget_units > 0 else STANDARD_PRODUCT_VERSION
    evidence = {
        "energy_system_digest": system.get("evidence_digest"),
        "battery_digest": battery_evidence_digest,
        "battery_horizon_ac_budget_kwh": battery_budget_units / 1_000_000,
        **(
            {
                "battery_observation": battery_observation,
                "battery_observation_digest": _digest(battery_observation),
            }
            if version == PRODUCT_VERSION
            else {}
        ),
        "generator_digest": generator_digest,
        "grid_digest": grid_digest,
        "load_set_digest": energy_load_set_digest(loads),
        "load_profiles": profiles
        if version == PRODUCT_VERSION
        else _standard_load_profiles(profiles),
        "load_profile_digests": sorted(
            digest for digest in (item.get("evidence_digest") for item in governed_loads) if digest
        ),
        "weather_snapshot_digests": sorted(
            str(item.get("snapshot_digest"))
            for item in weather_hours
            if item.get("snapshot_digest")
        ),
    }
    base = {
        "schema_version": SCHEMA_VERSION,
        "product_version": version,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "energy_system_id": system_id,
        "status": "verified" if not blockers else "blocked",
        "operational_eligible": not blockers,
        "battery_chemistry": battery_chemistry,
        "battery_soc_percent": round(battery_soc, 6),
        "battery_state_of_health_percent": (
            round(battery_soh, 6) if battery_soh is not None else None
        ),
        "reserve_soc_percent": round(reserve_soc, 6),
        "inverter_continuous_kw": _floor_capacity(inverter_kw),
        "inverter_peak_kva": _floor_capacity(inverter_peak_kva),
        "hourly_envelopes": envelopes,
        "evidence": evidence,
        "limitations": sorted(set(limitations)),
        "blocking_reasons": sorted(set(blockers)),
    }
    return CanonicalEnergyMicrogridCapability(**base, capability_digest=_digest(base))


def energy_capability_to_mpc_constraints(
    capability: CanonicalEnergyMicrogridCapability | dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Expose only governed energy constraints to the MPC boundary."""
    data = (
        capability.to_dict()
        if isinstance(capability, CanonicalEnergyMicrogridCapability)
        else capability
    )
    if data.get("status") != "verified" or not data.get("operational_eligible"):
        return {
            "status": "blocked",
            "reason": "canonical_energy_capability_not_operational",
            "blocking_reasons": list(
                data.get("blocking_reasons") or [data.get("reason") or "unknown"]
            ),
        }
    version = data.get("product_version")
    if version not in SUPPORTED_PRODUCT_VERSIONS:
        return {"status": "blocked", "reason": ENERGY_REQUALIFICATION_REQUIRED}
    if not battery_energy_evidence_current(
        data.get("evidence"),
        tenant_id=data.get("tenant_id"),
        project_id=data.get("project_id"),
        energy_system_id=data.get("energy_system_id"),
        now=now,
        product_version=version,
    ):
        return {"status": "blocked", "reason": BATTERY_OBSERVATION_EXPIRED}
    if not battery_envelopes_within_budget(data):
        return {"status": "blocked", "reason": "battery_envelopes_exceed_budget"}
    return {
        "status": "available",
        "energy_system_id": data["energy_system_id"],
        "minimum_reserved_soc_percent": data["reserve_soc_percent"],
        "hourly_energy_envelopes": [
            {
                "hour": item["hour"],
                "maximum_available_power_kw": item["maximum_continuous_load_kw"],
                "maximum_starting_kva": item["maximum_starting_kva"],
                "maximum_battery_discharge_kw": item["battery_discharge_limit_kw"],
                "permitted_load_ids": item["permitted_load_ids"],
                "energy_cost_per_kwh": item["energy_cost_per_kwh"],
                "renewable_fraction": item["renewable_fraction"],
            }
            for item in data["hourly_envelopes"]
        ],
        "energy_capability_digest": data["capability_digest"],
    }


def plan_shared_battery_recommendation(
    capability: CanonicalEnergyMicrogridCapability,
    requests: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Bounded exact reference for a battery-only shared-pump scenario.

    All requests compete in one call; one fixed-runtime event per hour, one shared
    pump, 8 requests and 24 forecast hours maximum. The caller must supply the
    complete owner-approved request set. This function never reserves, authorizes
    or dispatches anything; mixed-source, multi-pump and cross-owner plans block.
    """

    return _shared_energy_reference(capability, requests, now=now)


_SIMULATION_MAX_REQUESTS = 10
_SIMULATION_MAX_HOURS = 48
_SIMULATION_MAX_STATES = 200_000


class _SimulationStateLimit(Exception):
    """No recommendation is emitted when the exact search exceeds its bound."""


def simulate_shared_energy_recommendation(
    capability: CanonicalEnergyMicrogridCapability,
    requests: list[dict[str, Any]],
    *,
    governed_loads: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Offline sensitivity analysis; never a reservable/replayable recommendation.

    The scope stays within one canonical tenant/project/energy system and its
    load set. Sequential events may select different pumps; PV forecasts can
    offset battery AC draw under the same inverter. No recharge or independent
    grid/generator power is credited. One event per hour, conservative global
    rest, fixed runtimes, live-evidence validity and a deterministic state cap
    still apply. Inputs alone do not prove a physical installation.
    """

    def blocked(reason: str) -> dict[str, Any]:
        return {
            "status": "blocked",
            "reason": reason,
            "recommendation_only": True,
            "reservation_allowed": False,
            "execution_allowed": False,
        }

    try:
        if not energy_matches_loads(capability.to_dict(), governed_loads, now=now):
            return blocked("simulation_governed_loads_required")
        result = _shared_energy_reference(capability, requests, now=now, simulation=True)
        if result["status"] == "blocked":
            return blocked(result["reason"])
        return result
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError):
        return blocked("malformed_simulation_input")


def _shared_energy_reference(
    capability: CanonicalEnergyMicrogridCapability,
    requests: list[dict[str, Any]],
    *,
    now: datetime | None,
    simulation: bool = False,
) -> dict[str, Any]:
    def blocked(reason: str) -> dict[str, Any]:
        return {"status": "blocked", "reason": reason, "recommendation_only": True}

    data = capability.to_dict()
    if data.get("product_version") != PRODUCT_VERSION:
        return blocked("shared_battery_product_version_required")
    if data.get("capability_digest") != _digest(
        {key: value for key, value in data.items() if key != "capability_digest"}
    ):
        return blocked("energy_capability_digest_mismatch")
    if energy_capability_to_mpc_constraints(data, now=now)["status"] != "available":
        return blocked("qualified_energy_capability_required")
    evidence = data["evidence"]
    budget = evidence["battery_horizon_ac_budget_kwh"]
    obs = evidence.get("battery_observation") or {}
    if budget <= 0 or not obs:
        return blocked("qualified_positive_battery_budget_required")
    windows = data["hourly_envelopes"]
    max_hours = _SIMULATION_MAX_HOURS if simulation else 24
    max_requests = _SIMULATION_MAX_REQUESTS if simulation else 8
    if not 1 <= len(windows) <= max_hours or not 1 <= len(requests) <= max_requests:
        return blocked("reference_solver_scope_exceeded")
    excluded_sources = ("grid_available_kw", "generator_available_kw")
    if not simulation:
        excluded_sources += ("pv_available_kw",)
    if any(w[k] != 0 for w in windows for k in excluded_sources):
        return blocked("mixed_source_reference_not_supported")
    if simulation and any(
        _num(w["pv_available_kw"]) is None or w["pv_available_kw"] < 0 for w in windows
    ):
        return blocked("invalid_simulation_pv_forecast")
    hours = [_strict_instant(w["hour"]) for w in windows]
    if any(h is None or h.minute or h.second or h.microsecond for h in hours):
        return blocked("whole_hour_reference_required")
    evaluation_at = now or datetime.now(UTC)
    if hours[0] < evaluation_at:
        return blocked("past_reference_window")
    valid_until = _strict_instant(obs.get("valid_until"))
    if valid_until is None:
        return blocked("qualified_positive_battery_budget_required")
    origin = hours[0]
    # Sparse forecasts still consume elapsed time. Whole-hour starts and the
    # 60-minute runtime cap put the last possible end at the end of this slot.
    if hours[-1] - origin >= timedelta(hours=max_hours):
        return blocked("reference_solver_scope_exceeded")
    starts = [int((h - origin).total_seconds() // 60) for h in hours]
    profiles = evidence["load_profiles"]
    limit_kw = min(data["inverter_continuous_kw"], obs["maximum_discharge_kw"])
    inverter_kw = Decimal(str(data["inverter_continuous_kw"]))
    discharge_kw = Decimal(str(obs["maximum_discharge_kw"]))
    inverter_kva = Decimal(str(data["inverter_peak_kva"]))
    if simulation and (
        _num(data["inverter_continuous_kw"]) is None
        or _num(data["inverter_peak_kva"]) is None
        or inverter_kw <= 0
        or inverter_kva <= 0
    ):
        return blocked("invalid_simulation_inverter_limits")
    # Integer micro-kWh accounting rounds demand UP, never the supply.
    budget_units = int(Decimal(str(budget)) * 1_000_000)
    jobs = []
    ids = set()
    pumps = set()
    for request in requests:
        if not isinstance(request, dict):
            return blocked("invalid_request")
        rid = request.get("request_id")
        load_ids = request.get("required_load_ids")
        runtime = request.get("runtime_minutes")
        priority = request.get("priority")
        permitted_hours = request.get("eligible_hours")
        if (
            not isinstance(rid, str)
            or not rid.strip()
            or len(rid) > 128
            or rid in ids
            or request.get("tenant_id") != data["tenant_id"]
            or request.get("project_id") != data["project_id"]
            or request.get("energy_system_id") != data["energy_system_id"]
            or not isinstance(load_ids, list)
            or not load_ids
            or any(not isinstance(i, str) or i not in profiles for i in load_ids)
            or len(set(load_ids)) != len(load_ids)
            or type(runtime) is not int
            or not 1 <= runtime <= 60
            or type(priority) is not int
            or priority < 0
            or not isinstance(permitted_hours, list)
            or not permitted_hours
        ):
            return blocked("invalid_or_unbound_request")
        eligible = [_strict_instant(h) for h in permitted_hours]
        if any(h is None or h not in hours for h in eligible):
            return blocked("request_hour_outside_horizon")
        required = [profiles[i] for i in load_ids]
        pump_ids = {i for i in load_ids if profiles[i]["load_type"] == "main_pump"}
        if len(pump_ids) != 1:
            return blocked("single_shared_pump_required")
        pumps.update(pump_ids)
        if any(
            item["minimum_runtime_minutes"] is None
            or item["minimum_off_minutes"] is None
            or not 0 <= item["minimum_runtime_minutes"] <= runtime
            or item["minimum_off_minutes"] < 0
            for item in required
        ):
            return blocked("certified_runtime_and_rest_required")
        rest = math.ceil(max(item["minimum_off_minutes"] for item in required))
        kw = sum(Decimal(str(item["continuous_kw"])) for item in required)
        kva = sum(Decimal(str(item["starting_kva"])) for item in required)
        if kw > (inverter_kw if simulation else Decimal(str(limit_kw))) or kva > inverter_kva:
            return blocked("request_exceeds_source_power")
        units = int((kw * runtime * 1_000_000 / 60).to_integral_value(rounding=ROUND_CEILING))
        ids.add(rid)
        jobs.append(
            (
                rid,
                priority,
                runtime,
                units,
                frozenset(eligible),
                tuple(sorted(load_ids)),
                kw,
                rest,
            )
        )
    if not simulation and len(pumps) != 1:
        return blocked("single_shared_pump_required")
    jobs.sort(key=lambda j: j[0])
    priorities = sorted({j[1] for j in jobs})

    # Preserve the battery-only objective and exact search. The simulation uses
    # hour-specific draw (PV first), conservatively floors PV and rounds demand
    # up in micro-kWh. No forecast recharge is introduced into the one budget.
    draws = []
    for window in windows:
        hour_draws = []
        for job in jobs:
            draw = job[3]
            if simulation:
                pv_kw = min(Decimal(str(window["pv_available_kw"])), inverter_kw, job[6])
                if job[6] - pv_kw > discharge_kw:
                    hour_draws.append(None)
                    continue
                pv_units = int(pv_kw * job[2] * 1_000_000 / 60)
                draw -= pv_units
                # At published precision, rounding must not invent discharge
                # capacity at the exact instantaneous source limit.
                if draw > int(discharge_kw * job[2] * 1_000_000 / 60):
                    hour_draws.append(None)
                    continue
            hour_draws.append(draw)
        draws.append(hour_draws)

    def score(plan):
        chosen = [jobs[j] for _, j in plan]
        return tuple(sum(j[1] == priority for j in chosen) for priority in priorities) + (
            -sum(draws[i][k] for i, k in plan),
        )

    # Simulation only: jobs identical except for ID can exchange slots without
    # affecting any constraint or objective. Sorted IDs give the earliest tie-break.
    predecessors = [0] * len(jobs)
    if simulation:
        last = {}
        for k, job in enumerate(jobs):
            key = job[1:]
            predecessors[k] = last.get(key, 0)
            last[key] = 1 << k

    states = 0

    @cache
    def search(i, mask, rest, used):
        nonlocal states
        states += 1
        if simulation and states > _SIMULATION_MAX_STATES:
            raise _SimulationStateLimit
        if i == len(hours):
            return ()
        best = search(i + 1, mask, rest, used)
        for k, job in enumerate(jobs):
            draw = draws[i][k]
            if (
                mask & (1 << k)
                or predecessors[k] & ~mask
                or job[7] > rest
                or hours[i] not in job[4]
                or hours[i] + timedelta(minutes=job[2]) > valid_until
                or draw is None
                or used + draw > budget_units
            ):
                continue
            # Skip directly to the earliest feasible hour after the global rest.
            next_i = bisect_left(starts, starts[i] + job[2] + rest, lo=i + 1)
            candidate = ((i, k),) + search(next_i, mask | (1 << k), rest, used + draw)
            if score(candidate) > score(best) or (
                score(candidate) == score(best) and candidate < best
            ):
                best = candidate
        return best

    # v352 uses the maximum cooldown of the loads actually selected. Every
    # nonempty feasible plan has one of these maxima. The simulation applies
    # the same conservative global rest even across different pumps.
    solution = ()
    try:
        for cooldown in sorted({job[7] for job in jobs}):
            candidate = search(0, 0, cooldown, 0)
            search.cache_clear()
            if score(candidate) > score(solution) or (
                score(candidate) == score(solution) and candidate < solution
            ):
                solution = candidate
    except _SimulationStateLimit:
        return blocked("simulation_state_limit_exceeded")
    actions = [
        {
            "hour": windows[i]["hour"],
            "request_id": jobs[k][0],
            "runtime_minutes": jobs[k][2],
            "expected_total_power_kw": float(jobs[k][6]),
            "battery_energy_kwh": draws[i][k] / 1_000_000,
            **(
                {
                    "pv_energy_kwh": (jobs[k][3] - draws[i][k]) / 1_000_000,
                    "total_demand_kwh_rounded_up": jobs[k][3] / 1_000_000,
                }
                if simulation
                else {}
            ),
            "required_load_ids": list(jobs[k][5]),
        }
        for i, k in solution
    ]
    used = sum(draws[i][k] for i, k in solution)
    # Bind the complete normalized input set, including requests not selected.
    # An owner-side allocator must re-derive this digest from trusted requests;
    # neither a caller-supplied digest nor this pure plan authorizes a reservation.
    normalized_requests = [
        {
            "request_id": j[0],
            "priority": j[1],
            "runtime_minutes": j[2],
            "eligible_hours": sorted(h.isoformat() for h in j[4]),
            "required_load_ids": list(j[5]),
            "tenant_id": data["tenant_id"],
            "project_id": data["project_id"],
            "energy_system_id": data["energy_system_id"],
        }
        for j in jobs
    ]
    result = {
        "status": "available",
        "recommendation_only": True,
        "execution_allowed": False,
        "schema_version": "shared_battery_recommendation.v1",
        "tenant_id": data["tenant_id"],
        "project_id": data["project_id"],
        "energy_system_id": data["energy_system_id"],
        "battery_id": obs["battery_id"],
        "battery_evidence_digest": obs["evidence_digest"],
        "battery_observed_at": obs["observed_at"],
        "battery_valid_until": obs["valid_until"],
        "load_set_digest": evidence["load_set_digest"],
        "request_set_digest": _digest(normalized_requests),
        "energy_capability_digest": data["capability_digest"],
        "battery_observation_digest": evidence["battery_observation_digest"],
        "battery_energy_kwh": used / 1_000_000,
        "remaining_energy_kwh": (budget_units - used) / 1_000_000,
        "actions": actions,
        "unscheduled_request_ids": sorted(ids - {a["request_id"] for a in actions}),
    }
    if simulation:
        # A separate schema/status/digest prevents authority replay accepting
        # this output even when the experiment happens to be battery-only.
        result.update(
            status="simulated",
            schema_version="shared_energy_simulation.v1",
            reservation_allowed=False,
            physical_acceptance=False,
            source_policy="forecast_pv_first_then_battery_no_recharge",
            sequential_only=True,
            pv_energy_kwh=sum(jobs[k][3] - draws[i][k] for i, k in solution) / 1_000_000,
            total_demand_kwh_rounded_up=sum(jobs[k][3] for _, k in solution) / 1_000_000,
        )
        return {**result, "simulation_digest": _digest(result)}
    return {**result, "plan_digest": _digest(result)}


def reproduce_shared_battery_recommendation(
    payload: dict[str, Any],
    requests: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Rebuild a recommendation from server-owned persisted capability and requests.

    This is deliberately not an authentication, reservation or execution API.
    Later callers must resolve the latest certified owner observation, scope and
    approved entire request set in the same authority transaction.
    """
    try:
        capability = CanonicalEnergyMicrogridCapability(**payload)
        return plan_shared_battery_recommendation(capability, requests, now=now)
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError):
        return {
            "status": "blocked",
            "reason": "malformed_persisted_energy_or_plan_input",
            "recommendation_only": True,
        }
