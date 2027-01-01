"""M3 hourly energy-aware lexicographic irrigation MPC.

Deterministic, recommendation-only scheduler.  It consumes governed canonical
water state, the unified irrigation capability graph, commissioning gate,
hourly crop/weather demand and hourly energy envelopes.  It never dispatches
controllers and it fails closed when an execution prerequisite is absent.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from itertools import pairwise
from typing import Any

from api.irrigation_commissioning_certification import (
    shared_battery_recommendation_gate,
)

SCHEMA_VERSION = "hourly_energy_aware_irrigation_mpc.v1"
SOLVER_VERSION = "hourly-lex-mpc.v1"
SCHEDULE_DECIMALS = 6


def _digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _budget_precision(value: Decimal, rounding: str) -> Decimal:
    # Scaling keeps large finite budgets representable at the schedule's precision.
    units = value.scaleb(SCHEDULE_DECIMALS).to_integral_value(rounding=rounding)
    return units.scaleb(-SCHEDULE_DECIMALS)


def _allocation_volume(value: Any) -> Decimal | None:
    """A finite, non-negative m³ volume from a ``Decimal``, an exact decimal string or a number."""
    if isinstance(value, bool):
        return None
    try:
        volume = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return volume if volume.is_finite() and volume >= 0 else None


def _hour(value: Any) -> datetime | None:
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
class HourlyMPCAction:
    hour: str
    irrigation_depth_mm: float
    irrigation_volume_m3: float
    runtime_minutes: float
    expected_energy_kwh: float
    energy_cost: float
    renewable_fraction: float
    depletion_before_mm: float
    depletion_after_mm: float
    source_window_digest: str
    # The legacy field expected_energy_kwh remains hydraulic pump-only. The
    # explicitly named total/charge prevent consumers from silently changing units.
    expected_total_load_energy_kwh: float | None = None
    battery_energy_kwh: float | None = None
    shared_reservation_digest: str | None = None
    shared_request_id: str | None = None


def _action_payload(action: HourlyMPCAction) -> dict[str, Any]:
    return {k: v for k, v in asdict(action).items() if v is not None}


@dataclass(frozen=True)
class HourlyLexObjectives:
    j1_critical_stress_hours: int
    j2_total_water_mm: float
    j2_total_energy_kwh: float
    j3_yield_floor_preserved: bool | None
    j4_total_energy_cost: float
    j5_start_count: int
    j6_renewable_fraction: float


@dataclass(frozen=True)
class HourlyEnergyAwareMPCSchedule:
    schema_version: str
    solver_version: str
    tenant_id: str
    field_id: str
    season_id: str
    decision: str
    status: str
    execution_allowed: bool
    recommendation_only: bool
    horizon_start: str | None
    horizon_hours: int
    initial_depletion_mm: float
    final_depletion_mm: float
    taw_mm: float
    raw_mm: float
    required_refill_mm: float
    scheduled_irrigation_mm: float
    scheduled_volume_m3: float
    actions: list[dict[str, Any]]
    objectives: dict[str, Any]
    operating_state: str
    blocking_reasons: list[str]
    limitations: list[str]
    source_digests: dict[str, str]
    schedule_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _can_defer_to_cheaper_window(
    *,
    current_hour: dict[str, Any],
    future_hours: list[dict[str, Any]],
    state_dr: float,
    remaining: float,
    taw: float,
    raw: float,
    event_cap_mm: float,
    full_hour_depth_mm: float,
    min_depth_mm: float,
    daily_limit_mm: float,
    daily_depth_left: dict[date, Decimal],
    seasonal_depth_left_mm: float,
    last_action_time: datetime | None,
    last_runtime_minutes: float,
    minimum_off_microseconds: int | Decimal,
    area_ha: float,
    max_flow_lps: float,
) -> bool:
    """Return True iff deferring past `current_hour` to strictly cheaper (or equal-cost
    higher-renewable) later feasible window(s) satisfies `remaining` within per-day,
    per-event, min-runtime, and pump off-time limits without introducing crop stress.
    """
    if state_dr > raw:
        return False
    slot_cap = event_cap_mm if event_cap_mm < full_hour_depth_mm else full_hour_depth_mm
    sim_dr = state_dr
    later_cap = 0.0
    sim_daily: dict[date, float] = {d: float(v) for d, v in daily_depth_left.items()}
    sim_seasonal = seasonal_depth_left_mm
    sim_last_time = last_action_time
    sim_last_rt = last_runtime_minutes
    for nxt in future_hours:
        sim_dr = min(taw, max(0.0, sim_dr + nxt["etc_mm"] - nxt["rain_mm"]))
        is_cheaper = nxt["feasible"] and (nxt["cost"], -nxt["renewable"]) < (
            current_hour["cost"],
            -current_hour["renewable"],
        )
        can_start = True
        if is_cheaper and sim_last_time is not None:
            elapsed_next = nxt["hour"] - sim_last_time
            off_next = elapsed_next - timedelta(minutes=sim_last_rt)
            if off_next // timedelta(microseconds=1) < minimum_off_microseconds:
                can_start = False
        if is_cheaper and can_start and later_cap < remaining - 1e-9:
            nxt_day = nxt["hour"].date()
            day_rem = sim_daily.get(nxt_day, daily_limit_mm)
            need = max(0.0, remaining - later_cap)
            req = min(slot_cap, sim_dr, need)
            slot_apply = min(req, day_rem, sim_seasonal)
            if slot_apply < min_depth_mm and (need > min_depth_mm or slot_apply < req):
                slot_apply = 0.0
            if slot_apply > 1e-9:
                sim_after = max(0.0, sim_dr - slot_apply)
                if sim_after > raw:
                    return False
                sim_dr = sim_after
                later_cap += slot_apply
                sim_daily[nxt_day] = max(0.0, day_rem - slot_apply)
                sim_seasonal = max(0.0, sim_seasonal - slot_apply)
                sim_last_time = nxt["hour"]
                sim_last_rt = slot_apply * area_ha * 10.0 / (max_flow_lps * 0.06)
                continue
        if sim_dr > raw:
            return False
    return later_cap >= remaining - 1e-9


def _blocked(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    reasons: list[str],
    taw_mm: float = 0.0,
    raw_mm: float = 0.0,
    initial_depletion_mm: float = 0.0,
    source_digests: dict[str, str] | None = None,
) -> HourlyEnergyAwareMPCSchedule:
    payload = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "reasons": sorted(set(reasons)),
        "source_digests": source_digests or {},
    }
    return HourlyEnergyAwareMPCSchedule(
        schema_version=SCHEMA_VERSION,
        solver_version=SOLVER_VERSION,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        decision="blocked",
        status="blocked",
        execution_allowed=False,
        recommendation_only=True,
        horizon_start=None,
        horizon_hours=0,
        initial_depletion_mm=initial_depletion_mm,
        final_depletion_mm=initial_depletion_mm,
        taw_mm=taw_mm,
        raw_mm=raw_mm,
        required_refill_mm=0.0,
        scheduled_irrigation_mm=0.0,
        scheduled_volume_m3=0.0,
        actions=[],
        objectives=asdict(HourlyLexObjectives(0, 0.0, 0.0, None, 0.0, 0, 0.0)),
        operating_state="EMERGENCY_FAIL_CLOSED",
        blocking_reasons=sorted(set(reasons)),
        limitations=[],
        source_digests=source_digests or {},
        schedule_digest=_digest(payload),
    )


def _shared_allocation_windows(
    allocation: Any,
    capability: dict[str, Any],
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    now: datetime,
) -> dict[datetime, dict[str, Any]] | None:
    """Check adapter-produced allocation invariants again at the solver boundary."""
    if (
        not isinstance(allocation, dict)
        or capability.get("recommendation_only") is not True
        or capability.get("execution_allowed") is not False
        or capability.get("operational_eligible") is not False
    ):
        return None
    ev = capability.get("evidence")
    if not isinstance(ev, dict):
        return None
    physical = ev.get("shared_battery_planning")
    battery = ev.get("battery_energy_evidence")
    if not isinstance(physical, dict) or not isinstance(battery, dict):
        return None
    obs = battery.get("battery_observation")
    if not isinstance(obs, dict):
        return None
    for key, expected in (
        ("project_id", capability.get("project_id")),
        ("energy_system_id", capability.get("energy_system_id")),
        ("battery_id", obs.get("battery_id")),
        ("energy_capability_digest", ev.get("energy_capability_digest")),
        ("battery_observation_digest", battery.get("battery_observation_digest")),
        ("tenant_id", tenant_id),
        ("field_id", field_id),
        ("season_id", season_id),
        ("graph_digest", capability.get("irrigation_capability_digest")),
    ):
        if not isinstance(expected, str) or not expected or allocation.get(key) != expected:
            return None
    for key in (
        "reservation_digest",
        "plan_digest",
        "battery_observation_digest",
        "allocation_digest",
    ):
        value = allocation.get(key)
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(c not in "0123456789abcdef" for c in value)
        ):
            return None
    if allocation["allocation_digest"] != _digest(
        {k: v for k, v in allocation.items() if k != "allocation_digest"}
    ):
        return None
    try:
        until = datetime.fromisoformat(allocation["valid_until"])
    except (KeyError, TypeError, ValueError):
        return None
    if until.tzinfo is None or now.tzinfo is None or until <= now:
        return None
    reserved = _allocation_volume(allocation.get("reserved_kwh"))
    plan_reserved = _allocation_volume(allocation.get("plan_reserved_kwh"))
    budget = _allocation_volume(battery.get("battery_horizon_ac_budget_kwh"))
    if (
        reserved is None
        or plan_reserved is None
        or budget is None
        or not 0 < reserved <= plan_reserved <= budget
    ):
        return None
    if any(
        allocation.get(k) != physical.get(k)
        for k in (
            "required_total_power_kw",
            "required_starting_kva",
            "minimum_runtime_minutes",
            "minimum_off_minutes",
        )
    ):
        return None
    kw = _allocation_volume(allocation.get("required_total_power_kw"))
    kva = _allocation_volume(allocation.get("required_starting_kva"))
    min_runtime = _num(allocation.get("minimum_runtime_minutes"))
    min_off = _num(allocation.get("minimum_off_minutes"))
    required = allocation.get("required_load_ids")
    grants = allocation.get("actions")
    if (
        reserved is None
        or reserved <= 0
        or kw is None
        or kw <= 0
        or kva is None
        or kva <= 0
        or min_runtime is None
        or not 0 <= min_runtime <= 60
        or min_off is None
        or min_off < 0
        or not isinstance(required, list)
        or not required
        or required != sorted(capability.get("required_energy_load_ids") or [])
        or not isinstance(grants, list)
        or not 1 <= len(grants) <= 24
    ):
        return None
    hours = {}
    seen_requests = set()
    charged = Decimal(0)
    for grant in grants:
        if not isinstance(grant, dict):
            return None
        text = grant.get("hour")
        try:
            dt = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            return None
        hour = dt.astimezone(UTC)
        rt = grant.get("runtime_minutes")
        budget = _allocation_volume(grant.get("battery_energy_kwh"))
        request_id = grant.get("request_id")
        if (
            not isinstance(request_id, str)
            or not request_id
            or request_id in seen_requests
            or hour in hours
            or hour < now
            or hour.minute
            or hour.second
            or hour.microsecond
            or type(rt) is not int
            or not max(1, min_runtime) <= rt <= 60
            or hour + timedelta(minutes=rt) > until
            or budget is None
            or budget != _budget_precision(kw * rt / 60, ROUND_CEILING)
        ):
            return None
        charged += budget
        seen_requests.add(request_id)
        hours[hour] = grant
    if charged != reserved:
        return None
    ordered = sorted(hours)
    for first, second in pairwise(ordered):
        if (second - first).total_seconds() / 60 < hours[first]["runtime_minutes"] + min_off:
            return None
    return hours


def solve_hourly_energy_aware_mpc(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    canonical_water_state: dict[str, Any],
    irrigation_capability: dict[str, Any],
    commissioning_gate: dict[str, Any],
    hourly_forecast: list[dict[str, Any]],
    area_ha: float,
    maximum_horizon_hours: int = 72,
    minimum_runtime_minutes: float = 30.0,
    minimum_off_hours: float = 1,
    target_depletion_fraction_of_raw: float = 0.5,
    yield_floor_preserved: bool | None = None,
    water_allocation: dict[str, Any] | None = None,
    hourly_weather_product_digest: str | None = None,
    water_salinity_digest: str | None = None,
    application_efficiency: float | None = None,
    now: datetime | None = None,
) -> HourlyEnergyAwareMPCSchedule:
    """Build a governed hourly schedule using strict lexicographic priorities.

    Priority order: avoid critical stress, obey hard engineering/energy limits,
    preserve an externally governed yield floor when supplied, minimize water and
    energy cost, then minimize starts and maximize renewable use.

    ``water_allocation`` is the approved shared-aquifer budget for the horizon
    (``{"remaining_m3": ..., "digest": <64 hex>}``). It joins the seasonal balance as a
    hard volume ceiling — the schedule's volume never exceeds the smaller of the two — and
    its digest enters ``source_digests``. Zero remaining blocks, as an exhausted seasonal
    balance does. This is a read: nothing is reserved or consumed here.

    Every depth here refills the root zone (net). ``application_efficiency`` (a fraction) makes the
    volumes, runtimes and energy those of the pump (net / efficiency); without it they are net and
    the caller names that.
    """
    reasons: list[str] = []
    limitations: list[str] = []
    source_digests = {
        "water_state_digest": str(canonical_water_state.get("water_state_digest") or ""),
        "irrigation_capability_digest": str(
            irrigation_capability.get("irrigation_capability_digest") or ""
        ),
        "commissioning_executability_digest": str(
            commissioning_gate.get("executability_digest") or ""
        ),
        "weather_snapshot_digest": str(canonical_water_state.get("weather_snapshot_digest") or ""),
        "soil_profile_digest": str(canonical_water_state.get("soil_profile_digest") or ""),
        "season_state_digest": str(canonical_water_state.get("season_state_digest") or ""),
    }
    # Bind every consumed weather/energy hour, including hold and blocked schedules.
    # The existing consumer recomputes the digest over the entire source_digests map.
    source_digests["hourly_forecast_digest"] = _digest(hourly_forecast[:maximum_horizon_hours])
    if hourly_weather_product_digest is not None:
        source_digests["hourly_weather_product_digest"] = str(hourly_weather_product_digest)
    if water_salinity_digest is not None:
        source_digests["water_salinity_digest"] = str(water_salinity_digest)
    if not all(len(v) == 64 for v in source_digests.values()):
        reasons.append("COMPLETE_CANONICAL_SOURCE_DIGESTS_REQUIRED")
    if canonical_water_state.get("operational_eligible") is not True:
        reasons.append("CANONICAL_WATER_STATE_NOT_OPERATIONAL")
    if str(canonical_water_state.get("quality_status") or "").strip().lower() == "degraded":
        limitations.append("CANONICAL_WATER_STATE_DEGRADED")
        # list/tuple accepted; a single string is one limitation (iterating it would split it
        # into characters); any other shape (dict, number, None) carries no usable limitation.
        _raw_wlims = canonical_water_state.get("limitations")
        if isinstance(_raw_wlims, str):
            _raw_wlims = [_raw_wlims]
        elif not isinstance(_raw_wlims, (list, tuple)):
            _raw_wlims = []
        for _wlim in _raw_wlims:
            _wlim_s = str(_wlim).strip()
            if _wlim_s and _wlim_s not in limitations:
                limitations.append(_wlim_s)
    if irrigation_capability.get("status") not in {"verified", "available"}:
        reasons.append("IRRIGATION_CAPABILITY_GRAPH_BLOCKED")
    allocation = irrigation_capability.get("shared_battery_allocation")
    graph_evidence = irrigation_capability.get("evidence")
    battery_evidence = (
        graph_evidence.get("battery_energy_evidence") if isinstance(graph_evidence, dict) else None
    )
    physical_budget = (
        _num(battery_evidence.get("battery_horizon_ac_budget_kwh"))
        if isinstance(battery_evidence, dict)
        else None
    )
    shared_windows = None
    if allocation is not None:
        shared_windows = _shared_allocation_windows(
            allocation,
            irrigation_capability,
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            now=now or datetime.now(UTC),
        )
        if shared_windows is None:
            reasons.append("INVALID_SHARED_BATTERY_ALLOCATION")
        else:
            for name in (
                "reservation_digest",
                "plan_digest",
                "battery_observation_digest",
                "allocation_digest",
            ):
                source_digests[f"shared_battery_{name}"] = allocation[name]
    elif physical_budget is not None and physical_budget > 0:
        reasons.append("SHARED_BATTERY_ALLOCATION_REQUIRED")
    if allocation is not None:
        proof = shared_battery_recommendation_gate(
            capability=irrigation_capability,
            commissioning_gate=commissioning_gate,
            now=now,
        )
        if proof is None:
            reasons.append("SHARED_BATTERY_RECOMMENDATION_GATE_REQUIRED")
        else:
            source_digests["shared_battery_recommendation_gate_digest"] = proof[
                "recommendation_gate_digest"
            ]
    elif (
        commissioning_gate.get("status") != "executable"
        or commissioning_gate.get("execution_allowed") is not True
    ):
        reasons.append("COMMISSIONING_EXECUTABILITY_GATE_REQUIRED")

    taw = _num(canonical_water_state.get("taw_mm"))
    raw = _num(canonical_water_state.get("raw_mm"))
    dr = _num(canonical_water_state.get("depletion_mm"))
    area = _num(area_ha)
    if (
        taw is None
        or taw <= 0
        or raw is None
        or not (0 < raw <= taw)
        or dr is None
        or not (0 <= dr <= taw)
    ):
        reasons.append("VALID_WATER_STATE_REQUIRED")
    if area is None or area <= 0:
        reasons.append("VALID_IRRIGATED_AREA_REQUIRED")

    # Integers are finite even when their magnitude exceeds float precision.
    off_hours = minimum_off_hours if type(minimum_off_hours) is int else _num(minimum_off_hours)
    if off_hours is None or off_hours < 0:
        reasons.append("INVALID_MINIMUM_OFF_HOURS")

    max_flow_lps = _num(irrigation_capability.get("maximum_flow_lps"))
    max_daily_depth = _num(irrigation_capability.get("maximum_daily_depth_mm"))
    max_event_depth = _num(irrigation_capability.get("maximum_safe_depth_mm_event"))
    specific_energy = _num(irrigation_capability.get("specific_energy_kwh_m3"))
    if any(
        v is None or v <= 0
        for v in (max_flow_lps, max_daily_depth, max_event_depth, specific_energy)
    ):
        reasons.append("COMPLETE_ENGINEERING_CAPABILITY_REQUIRED")

    seasonal_balance = irrigation_capability.get("remaining_seasonal_volume_m3")
    seasonal_volume = _num(seasonal_balance)
    if seasonal_balance is not None:
        if seasonal_volume is None or seasonal_volume < 0:
            reasons.append("INVALID_REMAINING_SEASONAL_VOLUME")
        elif seasonal_volume == 0:
            reasons.append("SEASONAL_WATER_ALLOCATION_EXHAUSTED")

    aquifer_volume: Decimal | None = None
    if water_allocation is not None:
        allocation_digest = str(water_allocation.get("digest") or "")
        aquifer_volume = _allocation_volume(water_allocation.get("remaining_m3"))
        source_digests["aquifer_allocation_digest"] = allocation_digest
        if aquifer_volume is None or len(allocation_digest) != 64:
            reasons.append("INVALID_AQUIFER_ALLOCATION")
        elif aquifer_volume == 0:
            reasons.append("AQUIFER_ALLOCATION_EXHAUSTED")

    if not hourly_forecast:
        reasons.append("HOURLY_FORECAST_REQUIRED")
    if reasons:
        return _blocked(
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            reasons=reasons,
            taw_mm=taw or 0.0,
            raw_mm=raw or 0.0,
            initial_depletion_mm=dr or 0.0,
            source_digests=source_digests,
        )

    assert taw is not None and raw is not None and dr is not None and area is not None
    assert off_hours is not None
    if shared_windows is not None:
        off_hours = max(off_hours, allocation["minimum_off_minutes"] / 60)
        minimum_runtime_minutes = max(
            minimum_runtime_minutes, allocation["minimum_runtime_minutes"]
        )
    assert max_flow_lps is not None and max_daily_depth is not None
    assert max_event_depth is not None and specific_energy is not None
    if application_efficiency is not None:
        # One net millimetre costs 1/efficiency at the pump, so each hectare counts as that many
        # wherever depth meets volume or flow. The machine's daily depth is a pumped depth, stated
        # here net; the safe event depth is a root-zone refill cap, already net.
        area /= application_efficiency
        max_daily_depth *= application_efficiency

    hours: list[dict[str, Any]] = []
    previous_time: datetime | None = None
    for raw_hour in hourly_forecast[:maximum_horizon_hours]:
        when = _hour(raw_hour.get("hour"))
        etc = _num(raw_hour.get("etc_mm"))
        rain = _num(raw_hour.get("effective_rain_mm"))
        available_kw = _num(raw_hour.get("maximum_available_power_kw"))
        starting_kva = _num(raw_hour.get("maximum_starting_kva"))
        cost = _num(raw_hour.get("energy_cost_per_kwh"))
        renewable = _num(raw_hour.get("renewable_fraction"))
        permitted = raw_hour.get("permitted_load_ids")
        if when is None or etc is None or etc < 0 or rain is None or rain < 0:
            reasons.append("INVALID_HOURLY_CROP_WEATHER_INPUT")
            continue
        if previous_time is not None and when <= previous_time:
            reasons.append("HOURLY_FORECAST_NOT_STRICTLY_ORDERED")
        previous_time = when
        if any(v is None or v < 0 for v in (available_kw, starting_kva, cost, renewable)):
            reasons.append("INVALID_HOURLY_ENERGY_ENVELOPE")
            continue
        hours.append(
            {
                "hour": when,
                "etc_mm": etc,
                "rain_mm": rain,
                "available_kw": available_kw,
                "starting_kva": starting_kva,
                "cost": cost,
                "renewable": max(0.0, min(1.0, renewable)),
                "permitted_load_ids": list(permitted or []),
                "window_digest": str(raw_hour.get("energy_window_digest") or _digest(raw_hour)),
                **(
                    {"shared_grant": shared_windows.get(when)} if shared_windows is not None else {}
                ),
            }
        )
    if reasons or not hours:
        reasons.append("NO_VALID_HOURLY_WINDOWS") if not hours else None
        return _blocked(
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            reasons=reasons,
            taw_mm=taw,
            raw_mm=raw,
            initial_depletion_mm=dr,
            source_digests=source_digests,
        )

    pump_kw = max_flow_lps * specific_energy * 3.6
    pump_start_kva = _num(irrigation_capability.get("pump_starting_kva")) or pump_kw * 1.15
    required_load_ids = set(irrigation_capability.get("required_energy_load_ids") or [])
    feasible: list[dict[str, Any]] = []
    projected_dr = dr
    critical_hours_without_irrigation = 0
    for h in hours:
        projected_dr = min(taw, max(0.0, projected_dr + h["etc_mm"] - h["rain_mm"]))
        if projected_dr > raw:
            critical_hours_without_irrigation += 1
        loads_ok = not required_load_ids or required_load_ids.issubset(set(h["permitted_load_ids"]))
        h["feasible"] = (
            h["available_kw"] >= pump_kw and h["starting_kva"] >= pump_start_kva and loads_ok
        )
        if shared_windows is not None:
            grant = h["shared_grant"]
            h["feasible"] = bool(
                h["feasible"]
                and grant is not None
                and h["available_kw"] >= allocation["required_total_power_kw"]
                and h["starting_kva"] >= allocation["required_starting_kva"]
                and pump_kw <= allocation["required_total_power_kw"]
                and grant["runtime_minutes"] >= minimum_runtime_minutes
            )
        h["projected_dr"] = projected_dr
        if h["feasible"]:
            feasible.append(h)

    target_dr = max(0.0, min(raw, raw * target_depletion_fraction_of_raw))
    required_refill = max(0.0, dr - target_dr)
    forecast_net_demand = sum(h["etc_mm"] - h["rain_mm"] for h in hours)
    required_refill = min(taw, max(required_refill, max(0.0, dr + forecast_net_demand - raw)))
    if required_refill <= 1e-9:
        actions: list[HourlyMPCAction] = []
        _final_dr = min(taw, max(0.0, dr + forecast_net_demand))
    elif not feasible:
        return _blocked(
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            reasons=["NO_FEASIBLE_HOURLY_ENERGY_WINDOW"],
            taw_mm=taw,
            raw_mm=raw,
            initial_depletion_mm=dr,
            source_digests=source_digests,
        )
    else:
        # Lexicographic ordering: earliest stress prevention first, then lower cost,
        # fewer starts (larger event), then higher renewable fraction.
        feasible.sort(
            key=lambda h: (
                h["projected_dr"] <= raw,
                h["hour"],
                h["cost"],
                -h["renewable"],
            )
        )
        remaining = required_refill
        actions = []
        # Dates resolve to microseconds. Preserve decimal hours at exact restart boundaries.
        rest_hours = off_hours if type(off_hours) is int else Decimal(str(off_hours))
        minimum_off_microseconds = rest_hours * 3_600_000_000
        last_action_time: datetime | None = None
        state_dr = dr
        daily_limit = Decimal(str(max_daily_depth))
        daily_depth_left: dict[date, Decimal] = {}
        volume_per_mm = Decimal(str(area)) * 10
        seasonal_volume_left = (
            _budget_precision(Decimal(str(seasonal_volume)), ROUND_DOWN)
            if seasonal_volume is not None
            else Decimal("Infinity")
        )
        if aquifer_volume is not None:
            # The approved aquifer share is one more ceiling on the same running balance.
            seasonal_volume_left = min(
                seasonal_volume_left, _budget_precision(aquifer_volume, ROUND_DOWN)
            )
        depth_from_full_hour_const = max_flow_lps * 3.6 / (area * 10.0)
        min_depth_const = max_flow_lps * minimum_runtime_minutes * 0.06 / (area * 10.0)
        for idx, h in enumerate(hours):
            state_dr = min(taw, max(0.0, state_dr + h["etc_mm"] - h["rain_mm"]))
            if remaining <= 1e-9:
                continue
            if not h["feasible"]:
                continue
            if shared_windows is None and _can_defer_to_cheaper_window(
                current_hour=h,
                future_hours=hours[idx + 1 :],
                state_dr=state_dr,
                remaining=remaining,
                taw=taw,
                raw=raw,
                event_cap_mm=max_event_depth,
                full_hour_depth_mm=depth_from_full_hour_const,
                min_depth_mm=min_depth_const,
                daily_limit_mm=float(daily_limit),
                daily_depth_left=daily_depth_left,
                seasonal_depth_left_mm=float(seasonal_volume_left / volume_per_mm),
                last_action_time=last_action_time,
                last_runtime_minutes=actions[-1].runtime_minutes if actions else 0.0,
                minimum_off_microseconds=minimum_off_microseconds,
                area_ha=area,
                max_flow_lps=max_flow_lps,
            ):
                continue
            if last_action_time is not None:
                elapsed = h["hour"] - last_action_time
                off_time = elapsed - timedelta(minutes=actions[-1].runtime_minutes)
                if off_time // timedelta(microseconds=1) < minimum_off_microseconds:
                    continue
            depth_from_full_hour = max_flow_lps * 3.6 / (area * 10.0)
            min_depth = max_flow_lps * minimum_runtime_minutes * 0.06 / (area * 10.0)
            if shared_windows is not None:
                # The grant caps time AND kWh; use downward depth rounding and
                # upward micro-kWh accounting over the published runtime.
                depth_from_full_hour = min(
                    depth_from_full_hour,
                    max_flow_lps * h["shared_grant"]["runtime_minutes"] * 0.06 / (area * 10.0),
                )
            day = h["hour"].date()  # Forecast windows are normalized to UTC above.
            daily_remaining = daily_depth_left.get(day, daily_limit)
            requested_depth = min(remaining, max_event_depth, depth_from_full_hour, state_dr)
            # Round down to the published depth precision before deriving volume and energy.
            requested = Decimal(str(requested_depth))
            available = min(requested, daily_remaining, seasonal_volume_left / volume_per_mm)
            budgeted_depth = _budget_precision(available, ROUND_DOWN)
            depth = float(budgeted_depth)
            if depth < min_depth and (
                shared_windows is not None or remaining > min_depth or available < requested
            ):
                continue
            if depth <= 1e-9:
                continue
            runtime = depth * area * 10.0 / (max_flow_lps * 0.06)
            budgeted_volume = budgeted_depth * volume_per_mm
            volume = float(budgeted_volume)
            energy = volume * specific_energy
            shared_charge = None
            if shared_windows is not None:
                # Charge at the rounded-up published duration (also used for rest).
                runtime_decimal = budgeted_volume / (Decimal(str(max_flow_lps)) * Decimal("0.06"))
                published_runtime = runtime_decimal.quantize(
                    Decimal("0.001"), rounding=ROUND_CEILING
                )
                shared_charge = _budget_precision(
                    Decimal(str(allocation["required_total_power_kw"])) * published_runtime / 60,
                    ROUND_CEILING,
                )
                if published_runtime > h["shared_grant"][
                    "runtime_minutes"
                ] or shared_charge > Decimal(str(h["shared_grant"]["battery_energy_kwh"])):
                    continue
                runtime = float(published_runtime)
            action = HourlyMPCAction(
                hour=h["hour"].isoformat().replace("+00:00", "Z"),
                irrigation_depth_mm=round(depth, 6),
                irrigation_volume_m3=round(volume, 6),
                runtime_minutes=round(runtime, 3),
                expected_energy_kwh=round(energy, 6),
                energy_cost=round(
                    (float(shared_charge) if shared_charge is not None else energy) * h["cost"],
                    6,
                ),
                renewable_fraction=round(h["renewable"], 6),
                depletion_before_mm=round(state_dr, 6),
                depletion_after_mm=round(max(0.0, state_dr - depth), 6),
                source_window_digest=h["window_digest"],
                expected_total_load_energy_kwh=float(shared_charge)
                if shared_charge is not None
                else None,
                battery_energy_kwh=float(shared_charge) if shared_charge is not None else None,
                shared_reservation_digest=allocation["reservation_digest"]
                if shared_charge is not None
                else None,
                shared_request_id=h["shared_grant"]["request_id"]
                if shared_charge is not None
                else None,
            )
            actions.append(action)
            daily_depth_left[day] = daily_remaining - budgeted_depth
            # Reserve any fraction of a published volume unit against the seasonal balance.
            seasonal_volume_left -= _budget_precision(budgeted_volume, ROUND_CEILING)
            state_dr = max(0.0, state_dr - depth)
            remaining -= depth
            last_action_time = h["hour"]
        _final_dr = state_dr
        if remaining > 1e-6:
            limitations.append("HOURLY_CAPABILITY_COULD_NOT_SATISFY_FULL_REFILL_TARGET")

    total_depth = sum(a.irrigation_depth_mm for a in actions)
    total_volume = sum(a.irrigation_volume_m3 for a in actions)
    total_energy = sum(
        a.expected_total_load_energy_kwh
        if a.expected_total_load_energy_kwh is not None
        else a.expected_energy_kwh
        for a in actions
    )
    total_cost = sum(a.energy_cost for a in actions)
    renewable_energy = sum(
        (
            a.expected_total_load_energy_kwh
            if a.expected_total_load_energy_kwh is not None
            else a.expected_energy_kwh
        )
        * a.renewable_fraction
        for a in actions
    )
    renewable_fraction = renewable_energy / total_energy if total_energy > 0 else 0.0
    stress_hours = 0
    check_dr = dr
    action_by_hour = {a.hour: a for a in actions}
    for h in hours:
        check_dr = min(taw, max(0.0, check_dr + h["etc_mm"] - h["rain_mm"]))
        action = action_by_hour.get(h["hour"].isoformat().replace("+00:00", "Z"))
        if action:
            check_dr = max(0.0, check_dr - action.irrigation_depth_mm)
        if check_dr > raw:
            stress_hours += 1
    status = "verified" if stress_hours == 0 and not limitations else "degraded"
    decision = "irrigate" if actions else "hold"
    # Energy feasibility alone decides the operating state. Water-state degradation and
    # hydraulic/budget shortfalls stay in ``limitations`` (and already degrade ``status``);
    # labelling them ENERGY_CONSTRAINED misreports a data limitation as an energy constraint.
    operating_state = "ENERGY_CONSTRAINED" if len(feasible) < len(hours) else "NORMAL_OPTIMIZATION"
    objectives = HourlyLexObjectives(
        j1_critical_stress_hours=stress_hours,
        j2_total_water_mm=round(total_depth, 6),
        j2_total_energy_kwh=round(total_energy, 6),
        j3_yield_floor_preserved=yield_floor_preserved,
        j4_total_energy_cost=round(total_cost, 6),
        j5_start_count=len(actions),
        j6_renewable_fraction=round(renewable_fraction, 6),
    )
    payload = {
        "solver_version": SOLVER_VERSION,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "initial_depletion_mm": dr,
        "taw_mm": taw,
        "raw_mm": raw,
        "required_refill_mm": required_refill,
        "actions": [_action_payload(a) for a in actions],
        "objectives": asdict(objectives),
        "source_digests": source_digests,
    }
    return HourlyEnergyAwareMPCSchedule(
        schema_version=SCHEMA_VERSION,
        solver_version=SOLVER_VERSION,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        decision=decision,
        status=status,
        execution_allowed=False,
        recommendation_only=True,
        horizon_start=hours[0]["hour"].isoformat().replace("+00:00", "Z"),
        horizon_hours=len(hours),
        initial_depletion_mm=dr,
        final_depletion_mm=round(check_dr, 6),
        taw_mm=taw,
        raw_mm=raw,
        required_refill_mm=round(required_refill, 6),
        scheduled_irrigation_mm=round(total_depth, 6),
        scheduled_volume_m3=round(total_volume, 6),
        actions=[_action_payload(a) for a in actions],
        objectives=asdict(objectives),
        operating_state=operating_state,
        blocking_reasons=[],
        limitations=limitations,
        source_digests=source_digests,
        schedule_digest=_digest(payload),
    )
