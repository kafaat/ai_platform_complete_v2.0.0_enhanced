"""IRR-X1 vendor-neutral irrigation engineering kernel.

Pure SI calculations and governed summaries for manual, supervised, and
adapter-backed irrigation systems. Vendor metadata is optional and never
changes the domain equations.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from fractions import Fraction
from typing import Annotated, Any, Literal

from core.engines.deficit_irrigation import evaluate_deficit_irrigation
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StringConstraints,
    model_validator,
)

from api.irrigation_commissioning_runtime import tested_flow_m3_h
from api.irrigation_network import HourlyScenario, PumpingTest, simulate_hours
from shared import automatic_irrigation_run as automatic_run
from shared.agronomy.numeric_validation import (
    MIN_APPLICATION_EFFICIENCY,
    FiniteNumber,
    FiniteNumericInput,
    validate_finite_result,
)
from shared.contracts.soil.drainage_design import DrainSpacingScenario
from shared.precision_agriculture.nutrient_units import concentration_mg_l
from shared.security.specialty_authority import same_actor

# Catch-can diagnostics are local to the irrigation engineering workspace.
EvidenceText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
]


class CatchCanSample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sample_id: EvidenceText
    depth_mm: float = Field(strict=True, ge=0, allow_inf_nan=False)
    represented_area_m2: float = Field(strict=True, gt=0, allow_inf_nan=False)


class UniformitySurvey(BaseModel):
    """Explicit represented areas: equal areas or documented pivot annular areas."""

    model_config = ConfigDict(extra="forbid")
    evidence_ref: EvidenceText
    samples: list[CatchCanSample] = Field(min_length=4, max_length=10000)

    @model_validator(mode="after")
    def unique_sample_ids(self) -> UniformitySurvey:
        if len({sample.sample_id for sample in self.samples}) != len(self.samples):
            raise ValueError("catch-can sample IDs must be unique")
        return self


def calculate_uniformity(survey: UniformitySurvey) -> dict[str, Any]:
    """CU and lowest-area-quartile DU; interpolate the quartile boundary by area.

    The four-sample minimum is a calculation constraint, not a field-test standard.
    Areas must come from the supplied sampling design; no radial weights are inferred.
    The output does not establish compliance, efficiency, or execution eligibility.
    """
    max_area = max(sample.represented_area_m2 for sample in survey.samples)
    max_depth = max(sample.depth_mm for sample in survey.samples)
    scaled_areas = [sample.represented_area_m2 / max_area for sample in survey.samples]
    area_sum = math.fsum(scaled_areas)
    weights = [area / area_sum for area in scaled_areas]
    if any(weight == 0 for weight in weights):
        raise ValueError("catch-can represented areas exceed numeric resolution")
    result: dict[str, Any] = {
        "method": "area_weighted_cu_du_lq.v1",
        "evidence_ref": survey.evidence_ref,
        "input_quality": "operator_supplied_unverified",
        "sample_count": len(survey.samples),
        "status": "not_evaluated",
        "compliance_status": "not_evaluated",
        "mean_depth_mm": 0.0,
        "cu_pct": None,
        "du_low_quarter_pct": None,
        "reason": "zero_application_depth",
    }
    if max_depth == 0:
        return result
    depths = [sample.depth_mm / max_depth for sample in survey.samples]
    if any(
        sample.depth_mm > 0 and depth == 0
        for sample, depth in zip(survey.samples, depths, strict=True)
    ):
        raise ValueError("catch-can depths exceed numeric resolution")
    mean = math.fsum(weight * depth for weight, depth in zip(weights, depths, strict=True))
    if mean == 0:
        raise ValueError("weighted catch-can mean exceeds numeric resolution")
    deviation = math.fsum(
        weight * abs(depth - mean) for weight, depth in zip(weights, depths, strict=True)
    )
    remaining = 0.25
    low_quarter = []
    for depth, weight in sorted(zip(depths, weights, strict=True)):
        taken = min(remaining, weight)
        low_quarter.append(taken * depth)
        remaining -= taken
        if remaining <= 0:
            break
    result.update(
        status="calculated",
        reason=None,
        mean_depth_mm=min(mean, 1.0) * max_depth,
        cu_pct=round(100 * (1 - deviation / mean), 6),
        du_low_quarter_pct=round(100 * ((math.fsum(low_quarter) / 0.25) / mean), 6),
    )
    return result


class IrrigationSystemType(StrEnum):
    CENTER_PIVOT = "center_pivot"
    LINEAR_MOVE = "linear_move"
    REEL = "reel"
    SPRINKLER = "sprinkler"
    DRIP = "drip"
    PUMP_ONLY = "pump_only"
    VALVE_NETWORK = "valve_network"


class EvidenceLevel(StrEnum):
    MEASURED = "measured"
    COMMISSIONED = "commissioned"
    MANUFACTURER_SPEC = "manufacturer_spec"
    USER_DECLARED = "user_declared"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class ExecutionMode(StrEnum):
    RECOMMENDATION_ONLY = "recommendation_only"
    MANUAL_ESTIMATED = "manual_estimated"
    MANUAL_MEASURED = "manual_measured"
    SUPERVISED = "supervised"
    AUTOMATED = "automated"


class QualityStatus(StrEnum):
    PASS = "pass"
    DEGRADED = "degraded"
    FAIL = "fail"
    INCOMPLETE = "incomplete"


class EvidenceValue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: float | str | bool | None = None
    unit: str | None = None
    evidence_level: EvidenceLevel = EvidenceLevel.UNKNOWN
    source: str | None = None
    observed_at: str | None = None
    valid_until: str | None = None


class IrrigationSystemSpecification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str
    field_id: str
    season_id: str | None = None
    system_id: str
    name: str
    system_type: IrrigationSystemType
    manufacturer: str | None = None
    controller_vendor: str | None = None
    adapter_type: str | None = None
    execution_mode: ExecutionMode = ExecutionMode.RECOMMENDATION_ONLY

    irrigated_area_ha: FiniteNumber = Field(gt=0)
    application_efficiency: FiniteNumber = Field(default=0.8, gt=0, le=1)
    available_hours_per_day: float = Field(default=24.0, gt=0, le=24)
    design_flow_lps: float | None = Field(default=None, gt=0)
    measured_flow_lps: float | None = Field(default=None, gt=0)

    length_m: float | None = Field(default=None, gt=0)
    operating_arc_deg: float = Field(default=360.0, gt=0, le=360)
    full_revolution_hours: float | None = Field(default=None, gt=0)

    mainline_length_m: float = Field(default=0.0, ge=0)
    mainline_internal_diameter_mm: float | None = Field(default=None, gt=0)
    hazen_williams_c: float = Field(default=140.0, gt=0)
    elevation_change_m: float = 0.0
    minor_loss_m: float = Field(default=0.0, ge=0)
    required_terminal_pressure_bar: float | None = Field(default=None, ge=0)

    pump_efficiency: float = Field(default=0.72, gt=0, le=1)
    motor_efficiency: float = Field(default=0.9, gt=0, le=1)
    supply_voltage_v: float | None = Field(default=None, gt=0)
    power_factor: float = Field(default=0.85, gt=0, le=1)
    phases: int = Field(default=3, ge=1, le=3)

    evidence: dict[str, EvidenceValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def geometry_sanity(self) -> IrrigationSystemSpecification:
        if self.system_type == IrrigationSystemType.CENTER_PIVOT and self.length_m is None:
            raise ValueError("length_m is required for center_pivot")
        return self


class WaterDemandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    net_depth_mm: float = Field(gt=0)
    effective_rain_mm: float = Field(default=0, ge=0)


class EngineeringPreview(BaseModel):
    """A pure calculation supplies neither a stored design nor an execution decision."""

    model_config = ConfigDict(extra="forbid")
    result_kind: Literal["design_preview"] = "design_preview"
    persisted: Literal[False] = False
    dispatch_authorized: Literal[False] = False


class EngineeringResult(EngineeringPreview):
    status: QualityStatus
    blocking_constraints: list[str]
    warnings: list[str]
    calculations: dict[str, float | None]
    capability_graph: dict[str, Any]
    manual_operation: dict[str, Any]
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _flow_lps(spec: IrrigationSystemSpecification) -> tuple[float | None, str]:
    if spec.measured_flow_lps is not None:
        return spec.measured_flow_lps, "measured"
    if spec.design_flow_lps is not None:
        return spec.design_flow_lps, "design"
    return None, "unknown"


def _hazen_williams_head_loss_m(
    flow_lps: float, length_m: float, diameter_mm: float, c: float
) -> float:
    # SI Hazen-Williams: h_f = 10.67 L Q^1.852 / (C^1.852 d^4.87)
    q_m3_s = flow_lps / 1000.0
    d_m = diameter_mm / 1000.0
    return 10.67 * length_m * (q_m3_s**1.852) / ((c**1.852) * (d_m**4.87))


def calculate_irrigation_engineering(
    spec: IrrigationSystemSpecification,
    demand: WaterDemandInput,
) -> EngineeringResult:
    warnings: list[str] = []
    blockers: list[str] = []
    flow_lps, flow_source = _flow_lps(spec)

    net_depth_mm = max(demand.net_depth_mm - demand.effective_rain_mm, 0.0)
    gross_depth_mm = net_depth_mm / spec.application_efficiency if net_depth_mm > 0 else 0.0
    net_volume_m3 = net_depth_mm * spec.irrigated_area_ha * 10.0
    gross_volume_m3 = gross_depth_mm * spec.irrigated_area_ha * 10.0

    flow_m3_h = flow_lps * 3.6 if flow_lps is not None else None
    runtime_h = gross_volume_m3 / flow_m3_h if flow_m3_h else None
    application_rate_mm_h = flow_m3_h / (spec.irrigated_area_ha * 10.0) if flow_m3_h else None
    max_daily_delivery_mm = (
        application_rate_mm_h * spec.available_hours_per_day if application_rate_mm_h else None
    )

    velocity_m_s = None
    friction_loss_m = None
    if flow_lps is not None and spec.mainline_internal_diameter_mm is not None:
        area_m2 = math.pi * (spec.mainline_internal_diameter_mm / 1000.0) ** 2 / 4.0
        velocity_m_s = (flow_lps / 1000.0) / area_m2
        friction_loss_m = _hazen_williams_head_loss_m(
            flow_lps,
            spec.mainline_length_m,
            spec.mainline_internal_diameter_mm,
            spec.hazen_williams_c,
        )
        if velocity_m_s > 3.0:
            warnings.append("MAINLINE_VELOCITY_HIGH")
        elif velocity_m_s < 0.3:
            warnings.append("MAINLINE_VELOCITY_LOW")

    terminal_head_m = (spec.required_terminal_pressure_bar or 0.0) * 10.19716213
    tdh_m = None
    hydraulic_power_kw = None
    input_power_kw = None
    current_a = None
    if flow_lps is not None:
        tdh_m = max(
            terminal_head_m
            + (friction_loss_m or 0.0)
            + spec.elevation_change_m
            + spec.minor_loss_m,
            0.0,
        )
        hydraulic_power_kw = 9.80665 * (flow_lps / 1000.0) * tdh_m
        input_power_kw = hydraulic_power_kw / (spec.pump_efficiency * spec.motor_efficiency)
        if spec.supply_voltage_v and spec.phases == 3:
            current_a = (
                input_power_kw * 1000.0 / (math.sqrt(3) * spec.supply_voltage_v * spec.power_factor)
            )
        elif spec.supply_voltage_v:
            current_a = input_power_kw * 1000.0 / (spec.supply_voltage_v * spec.power_factor)

    if flow_lps is None:
        blockers.append("FLOW_RATE_REQUIRED_FOR_RUNTIME")
    if spec.mainline_length_m > 0 and spec.mainline_internal_diameter_mm is None:
        blockers.append("MAINLINE_DIAMETER_REQUIRED")
    if spec.required_terminal_pressure_bar is None:
        warnings.append("TERMINAL_PRESSURE_UNKNOWN")

    revolutions = None
    speed_percent = None
    if (
        spec.system_type == IrrigationSystemType.CENTER_PIVOT
        and runtime_h
        and spec.full_revolution_hours
    ):
        revolutions = runtime_h / spec.full_revolution_hours
        speed_percent = min(100.0, 100.0 / revolutions) if revolutions > 0 else 100.0

    supported_modes = [ExecutionMode.RECOMMENDATION_ONLY.value]
    if flow_lps is not None:
        supported_modes.append(ExecutionMode.MANUAL_ESTIMATED.value)
    if spec.measured_flow_lps is not None:
        supported_modes.append(ExecutionMode.MANUAL_MEASURED.value)
    if spec.adapter_type:
        supported_modes.append(ExecutionMode.SUPERVISED.value)

    status = (
        QualityStatus.FAIL
        if blockers
        else (QualityStatus.DEGRADED if warnings else QualityStatus.PASS)
    )
    calc: dict[str, float | None] = {
        "net_depth_mm": round(net_depth_mm, 4),
        "gross_depth_mm": round(gross_depth_mm, 4),
        "net_volume_m3": round(net_volume_m3, 3),
        "gross_volume_m3": round(gross_volume_m3, 3),
        "flow_lps": round(flow_lps, 4) if flow_lps is not None else None,
        "flow_m3_h": round(flow_m3_h, 4) if flow_m3_h is not None else None,
        "runtime_h": round(runtime_h, 4) if runtime_h is not None else None,
        "application_rate_mm_h": round(application_rate_mm_h, 5)
        if application_rate_mm_h is not None
        else None,
        "max_daily_delivery_mm": round(max_daily_delivery_mm, 4)
        if max_daily_delivery_mm is not None
        else None,
        "mainline_velocity_m_s": round(velocity_m_s, 4) if velocity_m_s is not None else None,
        "mainline_friction_loss_m": round(friction_loss_m, 4)
        if friction_loss_m is not None
        else None,
        "pump_tdh_m": round(tdh_m, 4) if tdh_m is not None else None,
        "hydraulic_power_kw": round(hydraulic_power_kw, 4)
        if hydraulic_power_kw is not None
        else None,
        "input_power_kw": round(input_power_kw, 4) if input_power_kw is not None else None,
        "estimated_current_a": round(current_a, 3) if current_a is not None else None,
        "estimated_revolutions": round(revolutions, 4) if revolutions is not None else None,
        "recommended_speed_percent": round(speed_percent, 2) if speed_percent is not None else None,
    }
    capability = {
        "system_type": spec.system_type.value,
        "flow_source": flow_source,
        "maximum_flow_m3_h": calc["flow_m3_h"],
        "maximum_daily_delivery_mm": calc["max_daily_delivery_mm"],
        "minimum_operating_pressure_bar": spec.required_terminal_pressure_bar,
        "estimated_input_power_kw": calc["input_power_kw"],
        "supported_execution_modes": sorted(set(supported_modes)),
        "commissioning_status": "not_certified",
        "blocking_constraints": blockers,
    }
    manual = {
        "execution_mode": (
            ExecutionMode.MANUAL_MEASURED.value
            if spec.measured_flow_lps is not None
            else ExecutionMode.MANUAL_ESTIMATED.value
            if flow_lps is not None
            else ExecutionMode.RECOMMENDATION_ONLY.value
        ),
        "target_depth_mm": calc["gross_depth_mm"],
        "target_volume_m3": calc["gross_volume_m3"],
        "estimated_runtime_h": calc["runtime_h"],
        "recommended_speed_percent": calc["recommended_speed_percent"],
        "requires_completion_confirmation": True,
        "ledger_update_allowed_before_confirmation": False,
    }
    payload = {
        "specification": spec.model_dump(mode="json"),
        "demand": demand.model_dump(mode="json"),
        "status": status.value,
        "blocking_constraints": blockers,
        "warnings": warnings,
        "calculations": calc,
        "capability_graph": capability,
        "manual_operation": manual,
    }
    return EngineeringResult(
        status=status,
        blocking_constraints=blockers,
        warnings=warnings,
        calculations=calc,
        capability_graph=capability,
        manual_operation=manual,
        content_digest=_digest(payload),
    )


# ── IRR-X1.7 Interactive Irrigation Engineering Calculator ──────────────────
class CropWaterContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    crop_type: str | None = None
    growth_stage: str | None = None
    kc: FiniteNumber | None = Field(default=None, gt=0, le=2.5)
    root_depth_m: float | None = Field(default=None, gt=0, le=5)
    allowable_depletion_fraction: float | None = Field(default=None, gt=0, le=1)


class SoilWaterContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    soil_type: str | None = None
    taw_mm: FiniteNumber | None = Field(default=None, ge=0)
    raw_mm: float | None = Field(default=None, ge=0)
    depletion_mm: FiniteNumber | None = Field(default=None, ge=0)
    infiltration_rate_mm_h: float | None = Field(default=None, gt=0)
    moisture_quality: EvidenceLevel = EvidenceLevel.UNKNOWN


class WeatherWaterContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    et0_mm_day: FiniteNumber | None = Field(default=None, ge=0)
    forecast_days: FiniteNumber = Field(default=1.0, gt=0, le=14)
    effective_rain_mm: FiniteNumber = Field(default=0.0, ge=0)
    forecast_quality: EvidenceLevel = EvidenceLevel.UNKNOWN


class PipeFittingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    elbows_90: int = Field(default=0, ge=0, le=1000)
    valves: int = Field(default=0, ge=0, le=1000)
    check_valves: int = Field(default=0, ge=0, le=1000)
    filters: int = Field(default=0, ge=0, le=1000)
    custom_minor_loss_m: float = Field(default=0.0, ge=0)


class InteractiveWaterDemandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(default="sahool", pattern=r"^(sahool|manual)$")
    manual_net_depth_mm: FiniteNumber | None = Field(default=None, gt=0)
    crop: CropWaterContext = Field(default_factory=CropWaterContext)
    soil: SoilWaterContext = Field(default_factory=SoilWaterContext)
    weather: WeatherWaterContext = Field(default_factory=WeatherWaterContext)

    @model_validator(mode="after")
    def validate_mode(self) -> InteractiveWaterDemandInput:
        if self.mode == "manual" and self.manual_net_depth_mm is None:
            raise ValueError("manual_net_depth_mm is required when mode=manual")
        return self


class DeficitScenarioInput(BaseModel):
    """Operator-declared hypothetical ETc fraction, not an irrigation target."""

    model_config = ConfigDict(extra="forbid")
    etc_fraction_pct: StrictInt = Field(ge=40, le=100)
    water_ec_ds_m: StrictFloat | None = Field(default=None, ge=0, allow_inf_nan=False)
    crop_salinity_threshold_ece_ds_m: StrictFloat | None = Field(
        default=None, gt=0, allow_inf_nan=False
    )
    evidence_ref: EvidenceText | None = None


def _assess_deficit_scenario(scenario: DeficitScenarioInput) -> dict[str, Any]:
    missing = [
        name
        for name in ("water_ec_ds_m", "crop_salinity_threshold_ece_ds_m", "evidence_ref")
        if getattr(scenario, name) is None
    ]
    result = {
        "status": "not_evaluated" if missing else "estimated",
        "input_quality": "operator_supplied_unverified",
        "etc_fraction_pct": scenario.etc_fraction_pct,
        "evidence_ref": scenario.evidence_ref,
        "missing_inputs": missing,
        "salinity_risk_heuristic": None,
        "literature_yield_penalty_pct": None,
        "execution_authorized": False,
    }
    if missing:
        return result
    estimate = evaluate_deficit_irrigation(
        etc_fraction=scenario.etc_fraction_pct,
        water_ec_ds_m=scenario.water_ec_ds_m,
        crop_salinity_threshold_ds_m=scenario.crop_salinity_threshold_ece_ds_m,
    )
    return {
        **result,
        "salinity_risk_heuristic": estimate.salinity_risk,
        "literature_yield_penalty_pct": round(estimate.yield_penalty_pct * 100, 2),
    }


class FertigationScenario(BaseModel):
    """Compare a supplied elemental N mass with a declared window. Never select a dose."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    recipe_ref: EvidenceText
    nitrogen_kg: float = Field(gt=0)
    injection_fraction: float = Field(gt=0, le=1)
    max_concentration_mg_l: float | None = Field(default=None, gt=0)

    def estimate(self, system: IrrigationSystemType, gross_m3: float) -> dict[str, Any]:
        result = {
            **self.model_dump(),
            "status": "not_evaluated",
            "input_quality": "operator_supplied_unverified",
            "injection_water_m3": None,
            "concentration_mg_l": None,
            "whole_irrigation_average_mg_l": None,
            "exceeds_declared_limit": None,
            "requires_agronomist_review": True,
            "execution_authorized": False,
        }
        if gross_m3 == 0:
            return {**result, "reason": "no_water_need"}
        if system != IrrigationSystemType.DRIP:
            return {**result, "reason": "unsupported_system"}

        window = gross_m3 * self.injection_fraction
        during = concentration_mg_l(self.nitrogen_kg, window)
        limit = self.max_concentration_mg_l
        return {
            **result,
            "status": "estimated",
            "reason": None,
            "injection_water_m3": window,
            "concentration_mg_l": during,
            "whole_irrigation_average_mg_l": concentration_mg_l(self.nitrogen_kg, gross_m3),
            "exceeds_declared_limit": None if limit is None else during > limit,
        }


class InteractiveIrrigationCalculationRequest(FiniteNumericInput):
    model_config = ConfigDict(extra="forbid")
    specification: IrrigationSystemSpecification
    water_demand: InteractiveWaterDemandInput
    fittings: PipeFittingsInput = Field(default_factory=PipeFittingsInput)
    safety_margin_m: float = Field(default=5.0, ge=0, le=100)
    installed_motor_power_kw: float | None = Field(default=None, gt=0)
    uniformity_survey: UniformitySurvey | None = None
    deficit_scenario: DeficitScenarioInput | None = None
    drainage_design: DrainSpacingScenario | None = None
    fertigation_scenario: FertigationScenario | None = None


class InteractiveIrrigationCalculationResult(EngineeringPreview):
    status: QualityStatus
    calculations: dict[str, float | None]
    water_demand: dict[str, Any]
    hydraulics: dict[str, Any]
    pump_energy: dict[str, Any]
    feasibility: dict[str, Any]
    warnings: list[str]
    blocking_constraints: list[str]
    explanations: list[str]
    assumptions: list[str]
    input_quality: dict[str, str]
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _derive_interactive_net_depth(
    demand: InteractiveWaterDemandInput,
) -> tuple[float, list[str], list[str]]:
    explanations: list[str] = []
    assumptions: list[str] = []
    if demand.mode == "manual":
        assert demand.manual_net_depth_mm is not None
        explanations.append("WATER_DEMAND_MANUAL_OVERRIDE")
        return demand.manual_net_depth_mm, explanations, assumptions

    soil = demand.soil
    weather = demand.weather
    crop = demand.crop
    if soil.depletion_mm is None:
        raise ValueError("soil.depletion_mm is required when mode=sahool")

    forecast_etc = 0.0
    if weather.et0_mm_day is not None and crop.kc is not None:
        forecast_etc = weather.et0_mm_day * crop.kc * weather.forecast_days
        explanations.append("ETC_FROM_ET0_TIMES_KC")
    else:
        assumptions.append("FORECAST_ETC_NOT_INCLUDED_MISSING_ET0_OR_KC")

    net_depth = max(soil.depletion_mm + forecast_etc - weather.effective_rain_mm, 0.0)
    explanations.append("NET_DEPTH_EQUALS_DEPLETION_PLUS_FORECAST_ETC_MINUS_EFFECTIVE_RAIN")
    if soil.taw_mm is not None:
        if net_depth > soil.taw_mm:
            net_depth = soil.taw_mm
            explanations.append("NET_DEPTH_CAPPED_AT_TAW")
    if soil.raw_mm is not None and soil.depletion_mm > soil.raw_mm:
        explanations.append("SOIL_DEPLETION_EXCEEDS_RAW")
    return net_depth, explanations, assumptions


def _estimated_minor_loss_m(
    flow_lps: float | None, diameter_mm: float | None, fittings: PipeFittingsInput
) -> float:
    if flow_lps is None or diameter_mm is None:
        return fittings.custom_minor_loss_m
    area_m2 = math.pi * (diameter_mm / 1000.0) ** 2 / 4.0
    velocity = (flow_lps / 1000.0) / area_m2
    velocity_head = velocity**2 / (2 * 9.80665)
    k_total = (
        fittings.elbows_90 * 0.9
        + fittings.valves * 0.2
        + fittings.check_valves * 2.0
        + fittings.filters * 3.0
    )
    return k_total * velocity_head + fittings.custom_minor_loss_m


def calculate_interactive_irrigation_engineering(
    req: InteractiveIrrigationCalculationRequest,
) -> InteractiveIrrigationCalculationResult:
    net_depth_mm, explanations, assumptions = _derive_interactive_net_depth(req.water_demand)
    base = calculate_irrigation_engineering(
        req.specification,
        WaterDemandInput(net_depth_mm=max(net_depth_mm, 0.0001), effective_rain_mm=0),
    )
    calc = dict(base.calculations)
    flow_lps, flow_source = _flow_lps(req.specification)
    fittings_loss_m = _estimated_minor_loss_m(
        flow_lps,
        req.specification.mainline_internal_diameter_mm,
        req.fittings,
    )
    terminal_head_m = (req.specification.required_terminal_pressure_bar or 0.0) * 10.19716213
    tdh_m = None
    hydraulic_power_kw = None
    input_power_kw = None
    required_pressure_bar = None
    if flow_lps is not None:
        tdh_m = max(
            terminal_head_m
            + (calc.get("mainline_friction_loss_m") or 0.0)
            + fittings_loss_m
            + req.specification.elevation_change_m
            + req.safety_margin_m,
            0.0,
        )
        required_pressure_bar = tdh_m / 10.19716213
        hydraulic_power_kw = 9.80665 * (flow_lps / 1000.0) * tdh_m
        input_power_kw = hydraulic_power_kw / (
            req.specification.pump_efficiency * req.specification.motor_efficiency
        )

    warnings = list(base.warnings)
    blockers = list(base.blocking_constraints)
    velocity = calc.get("mainline_velocity_m_s")
    if velocity is not None:
        if velocity > 2.0 and "MAINLINE_VELOCITY_HIGH" not in warnings:
            warnings.append("MAINLINE_VELOCITY_ABOVE_PREFERRED_RANGE")
        elif velocity < 0.5:
            warnings.append("MAINLINE_VELOCITY_BELOW_PREFERRED_RANGE")

    infiltration = req.water_demand.soil.infiltration_rate_mm_h
    application_rate = calc.get("application_rate_mm_h")
    split_application = False
    if (
        infiltration is not None
        and application_rate is not None
        and application_rate > infiltration
    ):
        warnings.append("APPLICATION_RATE_EXCEEDS_SOIL_INFILTRATION")
        split_application = True
        explanations.append("SPLIT_IRRIGATION_RECOMMENDED_TO_REDUCE_RUNOFF")

    motor_margin_kw = None
    motor_sufficient = None
    if req.installed_motor_power_kw is not None and input_power_kw is not None:
        motor_margin_kw = req.installed_motor_power_kw - input_power_kw
        motor_sufficient = motor_margin_kw >= 0
        if not motor_sufficient:
            blockers.append("INSTALLED_MOTOR_POWER_INSUFFICIENT")

    critical_quality = {
        "flow": flow_source,
        "soil_moisture": req.water_demand.soil.moisture_quality.value,
        "weather": req.water_demand.weather.forecast_quality.value,
        "water_demand": "operator_declared" if req.water_demand.mode == "manual" else "derived",
    }
    if req.water_demand.mode == "manual":
        assumptions.append("MANUAL_WATER_DEPTH_NOT_VALIDATED_AGAINST_WATER_TRUTH")
    if flow_source == "unknown":
        assumptions.append("RUNTIME_UNAVAILABLE_WITHOUT_FLOW")

    status = (
        QualityStatus.FAIL
        if blockers
        else (QualityStatus.DEGRADED if warnings or assumptions else QualityStatus.PASS)
    )
    gross_m3 = (
        net_depth_mm
        / req.specification.application_efficiency
        * req.specification.irrigated_area_ha
        * 10.0
    )
    calc.update(
        {
            "net_depth_mm": round(net_depth_mm, 4),
            "gross_depth_mm": round(net_depth_mm / req.specification.application_efficiency, 4),
            "net_volume_m3": round(net_depth_mm * req.specification.irrigated_area_ha * 10.0, 3),
            "gross_volume_m3": round(gross_m3, 3),
            "minor_fittings_loss_m": round(fittings_loss_m, 4),
            "required_tdh_m": round(tdh_m, 4) if tdh_m is not None else None,
            "required_pressure_bar": round(required_pressure_bar, 4)
            if required_pressure_bar is not None
            else None,
            "hydraulic_power_kw": round(hydraulic_power_kw, 4)
            if hydraulic_power_kw is not None
            else None,
            "required_input_power_kw": round(input_power_kw, 4)
            if input_power_kw is not None
            else None,
            "installed_motor_margin_kw": round(motor_margin_kw, 4)
            if motor_margin_kw is not None
            else None,
        }
    )
    if calc.get("flow_m3_h"):
        calc["runtime_h"] = round(calc["gross_volume_m3"] / calc["flow_m3_h"], 4)

    request_payload = req.model_dump(mode="json")
    # Keep both the legacy response shape and the digest when no extra evidence was supplied.
    design = {}
    if req.drainage_design is None:
        request_payload.pop("drainage_design")
    else:
        design["drainage_design"] = {
            **req.drainage_design.assessment(),
            "input_quality": "operator_supplied_unverified",
            "execution_authorized": False,
        }
    nutrients = {}
    if req.fertigation_scenario is None:
        request_payload.pop("fertigation_scenario")
    else:
        # Use the actual net demand before rounding, never the positive hydraulic placeholder.
        nutrients["fertigation_scenario"] = req.fertigation_scenario.estimate(
            req.specification.system_type, gross_m3
        )
    uniformity = None
    if req.uniformity_survey is None:
        # Preserve the pre-existing digest for requests without a survey.
        request_payload.pop("uniformity_survey")
    else:
        uniformity = calculate_uniformity(req.uniformity_survey)

    deficit_scenario = None
    if req.deficit_scenario is None:
        request_payload.pop("deficit_scenario")
    else:
        deficit_scenario = _assess_deficit_scenario(req.deficit_scenario)

    payload = {
        "request": request_payload,
        **design,
        **nutrients,
        "status": status.value,
        "calculations": calc,
        "warnings": sorted(set(warnings)),
        "blocking_constraints": sorted(set(blockers)),
        "explanations": explanations,
        "assumptions": assumptions,
        "input_quality": critical_quality,
    }
    if nutrients or design:
        validate_finite_result(payload)
    if uniformity is not None:
        payload["uniformity"] = uniformity
    if deficit_scenario is not None:
        payload["deficit_scenario"] = deficit_scenario
    return InteractiveIrrigationCalculationResult(
        status=status,
        calculations=calc,
        water_demand={
            **nutrients,
            **({"deficit_scenario": deficit_scenario} if deficit_scenario is not None else {}),
            "mode": req.water_demand.mode,
            "crop_type": req.water_demand.crop.crop_type,
            "growth_stage": req.water_demand.crop.growth_stage,
            "et0_mm_day": req.water_demand.weather.et0_mm_day,
            "kc": req.water_demand.crop.kc,
            "forecast_days": req.water_demand.weather.forecast_days,
            "effective_rain_mm": req.water_demand.weather.effective_rain_mm,
            "soil_depletion_mm": req.water_demand.soil.depletion_mm,
            "taw_mm": req.water_demand.soil.taw_mm,
            "raw_mm": req.water_demand.soil.raw_mm,
            "net_depth_mm": calc["net_depth_mm"],
            "gross_depth_mm": calc["gross_depth_mm"],
            "gross_volume_m3": calc["gross_volume_m3"],
            "split_application_recommended": split_application,
        },
        hydraulics={
            **design,
            **({"uniformity": uniformity} if uniformity is not None else {}),
            "flow_source": flow_source,
            "flow_m3_h": calc.get("flow_m3_h"),
            "velocity_m_s": calc.get("mainline_velocity_m_s"),
            "friction_loss_m": calc.get("mainline_friction_loss_m"),
            "minor_fittings_loss_m": calc.get("minor_fittings_loss_m"),
            "elevation_head_m": req.specification.elevation_change_m,
            "terminal_head_m": round(terminal_head_m, 4),
            "safety_margin_m": req.safety_margin_m,
            "required_tdh_m": calc.get("required_tdh_m"),
            "required_pressure_bar": calc.get("required_pressure_bar"),
        },
        pump_energy={
            "hydraulic_power_kw": calc.get("hydraulic_power_kw"),
            "required_input_power_kw": calc.get("required_input_power_kw"),
            "installed_motor_power_kw": req.installed_motor_power_kw,
            "installed_motor_margin_kw": calc.get("installed_motor_margin_kw"),
        },
        feasibility={
            "status": status.value,
            "motor_sufficient": motor_sufficient,
            "split_application_recommended": split_application,
            "execution_authorized": False,
            "result_class": "engineering_estimate",
        },
        warnings=sorted(set(warnings)),
        blocking_constraints=sorted(set(blockers)),
        explanations=explanations,
        assumptions=assumptions,
        input_quality=critical_quality,
        content_digest=_digest(payload),
    )


# ── IRR-X1.8 Reservoir, Booster and Optional Multi-Pivot Network ─────────────
class WellSupplyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    well_id: str
    pumping_test: PumpingTest | None = None
    available_flow_m3_h: float = Field(ge=0, allow_inf_nan=False)
    enabled: bool = True


class ReservoirInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reservoir_id: str
    capacity_m3: float = Field(gt=0)
    current_volume_m3: float = Field(ge=0)
    minimum_operating_volume_m3: float = Field(default=0, ge=0)
    evaporation_loss_m3_h: float = Field(default=0, ge=0)
    seepage_loss_m3_h: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_levels(self) -> ReservoirInput:
        if self.current_volume_m3 > self.capacity_m3:
            raise ValueError("reservoir current volume cannot exceed capacity")
        if self.minimum_operating_volume_m3 > self.current_volume_m3:
            raise ValueError("reservoir minimum operating volume cannot exceed current volume")
        return self


class BoosterPumpInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pump_id: str
    design_flow_m3_h: float = Field(gt=0)
    design_head_m: float | None = Field(default=None, gt=0)
    installed_motor_power_kw: float | None = Field(default=None, gt=0)
    pump_efficiency: float = Field(default=0.78, gt=0, le=1)
    motor_efficiency: float = Field(default=0.92, gt=0, le=1)
    suction_loss_m: float = Field(default=0, ge=0)
    minimum_suction_head_m: float | None = Field(default=None, ge=0)


class HydraulicSegmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segment_id: str
    from_node: str
    to_node: str
    length_m: float = Field(gt=0)
    internal_diameter_mm: float = Field(gt=0)
    hazen_williams_c: float = Field(default=140, gt=0)
    elevation_change_m: float = 0
    minor_loss_m: float = Field(default=0, ge=0)


class PivotMachineInput(BaseModel):
    """Backward-compatible IRR-X1.8 pivot contract."""

    model_config = ConfigDict(extra="forbid")
    pivot_id: str
    name: str
    field_id: str
    enabled: bool = True
    radius_m: float = Field(gt=0)
    operating_arc_deg: float = Field(default=360, gt=0, le=360)
    design_flow_m3_h: float = Field(gt=0)
    required_inlet_pressure_bar: float = Field(ge=0)
    full_revolution_hours: float | None = Field(default=None, gt=0)

    @property
    def irrigated_area_ha(self) -> float:
        return math.pi * self.radius_m**2 * (self.operating_arc_deg / 360.0) / 10000.0


class IrrigationMachineInput(BaseModel):
    """Vendor-neutral terminal irrigation system attached to the hydraulic network."""

    model_config = ConfigDict(extra="forbid")
    machine_id: str
    name: str
    field_id: str
    system_type: IrrigationSystemType
    enabled: bool = True
    design_flow_m3_h: float = Field(gt=0)
    required_inlet_pressure_bar: float = Field(ge=0)

    # Pivot / linear / reel geometry
    radius_m: float | None = Field(default=None, gt=0)
    operating_arc_deg: float | None = Field(default=None, gt=0, le=360)
    machine_length_m: float | None = Field(default=None, gt=0)
    travel_length_m: float | None = Field(default=None, gt=0)
    hose_length_m: float | None = Field(default=None, gt=0)
    hose_internal_diameter_mm: float | None = Field(default=None, gt=0)

    # Drip / sprinkler / valve-network parameters
    zone_count: int | None = Field(default=None, ge=1)
    concurrent_zones: int | None = Field(default=None, ge=1)
    emitter_count: int | None = Field(default=None, ge=1)
    emitter_flow_lph: float | None = Field(default=None, gt=0)
    sprinkler_count: int | None = Field(default=None, ge=1)
    sprinkler_flow_m3_h: float | None = Field(default=None, gt=0)
    wetted_area_ha: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_system_specific_fields(self) -> IrrigationMachineInput:
        if self.system_type == IrrigationSystemType.CENTER_PIVOT and self.radius_m is None:
            raise ValueError("radius_m is required for center_pivot")
        if self.system_type == IrrigationSystemType.LINEAR_MOVE and self.machine_length_m is None:
            raise ValueError("machine_length_m is required for linear_move")
        if self.system_type == IrrigationSystemType.REEL and self.hose_length_m is None:
            raise ValueError("hose_length_m is required for reel")
        if self.system_type == IrrigationSystemType.DRIP:
            if self.zone_count is None or self.concurrent_zones is None:
                raise ValueError("zone_count and concurrent_zones are required for drip")
            if self.concurrent_zones > self.zone_count:
                raise ValueError("concurrent_zones cannot exceed zone_count")
        if self.system_type == IrrigationSystemType.SPRINKLER and self.sprinkler_count is None:
            raise ValueError("sprinkler_count is required for sprinkler")
        if self.system_type == IrrigationSystemType.VALVE_NETWORK:
            if self.zone_count is None or self.concurrent_zones is None:
                raise ValueError("zone_count and concurrent_zones are required for valve_network")
            if self.concurrent_zones > self.zone_count:
                raise ValueError("concurrent_zones cannot exceed zone_count")
        return self

    @property
    def irrigated_area_ha(self) -> float | None:
        if self.system_type == IrrigationSystemType.CENTER_PIVOT and self.radius_m:
            arc = self.operating_arc_deg or 360.0
            return math.pi * self.radius_m**2 * (arc / 360.0) / 10000.0
        return self.wetted_area_ha


class ReservoirBoosterNetworkRequest(FiniteNumericInput):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str
    field_id: str
    season_id: str | None = None
    required_gross_volume_m3: float = Field(gt=0)
    hourly_scenario: HourlyScenario | None = None
    wells: list[WellSupplyInput] = Field(default_factory=list)
    reservoir: ReservoirInput
    booster: BoosterPumpInput
    segments: list[HydraulicSegmentInput] = Field(min_length=1)
    # IRR-X1.9 canonical contract. Empty means pump-only/network-only.
    irrigation_machines: list[IrrigationMachineInput] = Field(default_factory=list)
    requested_machine_ids: list[str] = Field(default_factory=list)
    # IRR-X1.8 compatibility aliases retained for old clients.
    pivots: list[PivotMachineInput] = Field(default_factory=list)
    requested_pivot_ids: list[str] = Field(default_factory=list)
    safety_margin_m: float = Field(default=5, ge=0, le=100)

    @model_validator(mode="after")
    def validate_network(self) -> ReservoirBoosterNetworkRequest:
        well_ids = [well.well_id for well in self.wells]
        if len(well_ids) != len(set(well_ids)):
            raise ValueError("duplicate well ids in reservoir network")
        machine_ids = {m.machine_id for m in self.irrigation_machines}
        unknown_machines = set(self.requested_machine_ids) - machine_ids
        if unknown_machines:
            raise ValueError(f"unknown requested machine ids: {sorted(unknown_machines)}")
        pivot_ids = {p.pivot_id for p in self.pivots}
        unknown_pivots = set(self.requested_pivot_ids) - pivot_ids
        if unknown_pivots:
            raise ValueError(f"unknown requested pivot ids: {sorted(unknown_pivots)}")
        if self.irrigation_machines and self.pivots:
            raise ValueError("use irrigation_machines or legacy pivots, not both")
        return self


class ReservoirBoosterNetworkResult(EngineeringPreview):
    status: QualityStatus
    machine_mode: str
    selected_machines: list[dict[str, Any]]
    # Backward-compatible IRR-X1.8 result aliases.
    pivot_mode: str
    selected_pivots: list[dict[str, Any]]
    reservoir_balance: dict[str, Any]
    booster: dict[str, Any]
    segments: list[dict[str, Any]]
    scenarios: list[dict[str, Any]]
    warnings: list[str]
    blocking_constraints: list[str]
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _segment_hazen_loss_m(flow_m3_h: float, segment: HydraulicSegmentInput) -> tuple[float, float]:
    q_m3_s = flow_m3_h / 3600.0
    d_m = segment.internal_diameter_mm / 1000.0
    area = math.pi * d_m**2 / 4.0
    velocity = q_m3_s / area
    friction = (
        10.67 * segment.length_m * q_m3_s**1.852 / (segment.hazen_williams_c**1.852 * d_m**4.87)
    )
    total = friction + segment.minor_loss_m + segment.elevation_change_m
    return velocity, total


def _legacy_pivot_as_machine(pivot: PivotMachineInput) -> IrrigationMachineInput:
    return IrrigationMachineInput(
        machine_id=pivot.pivot_id,
        name=pivot.name,
        field_id=pivot.field_id,
        system_type=IrrigationSystemType.CENTER_PIVOT,
        enabled=pivot.enabled,
        radius_m=pivot.radius_m,
        operating_arc_deg=pivot.operating_arc_deg,
        design_flow_m3_h=pivot.design_flow_m3_h,
        required_inlet_pressure_bar=pivot.required_inlet_pressure_bar,
    )


def _machine_metrics(machine: IrrigationMachineInput) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "machine_id": machine.machine_id,
        "name": machine.name,
        "field_id": machine.field_id,
        "system_type": machine.system_type.value,
        "design_flow_m3_h": machine.design_flow_m3_h,
        "required_inlet_pressure_bar": machine.required_inlet_pressure_bar,
        "area_ha": round(machine.irrigated_area_ha, 4) if machine.irrigated_area_ha else None,
    }
    if machine.system_type in {IrrigationSystemType.DRIP, IrrigationSystemType.VALVE_NETWORK}:
        metrics.update(
            {"zone_count": machine.zone_count, "concurrent_zones": machine.concurrent_zones}
        )
    if (
        machine.system_type == IrrigationSystemType.DRIP
        and machine.emitter_count
        and machine.emitter_flow_lph
    ):
        emitter_flow = machine.emitter_count * machine.emitter_flow_lph / 1000.0
        metrics["emitter_aggregate_flow_m3_h"] = round(emitter_flow, 4)
        metrics["declared_vs_emitter_flow_delta_m3_h"] = round(
            machine.design_flow_m3_h - emitter_flow, 4
        )
    if (
        machine.system_type == IrrigationSystemType.SPRINKLER
        and machine.sprinkler_count
        and machine.sprinkler_flow_m3_h
    ):
        sprinkler_flow = machine.sprinkler_count * machine.sprinkler_flow_m3_h
        metrics["sprinkler_aggregate_flow_m3_h"] = round(sprinkler_flow, 4)
        metrics["declared_vs_sprinkler_flow_delta_m3_h"] = round(
            machine.design_flow_m3_h - sprinkler_flow, 4
        )
    if machine.system_type == IrrigationSystemType.REEL:
        metrics.update(
            {
                "hose_length_m": machine.hose_length_m,
                "hose_internal_diameter_mm": machine.hose_internal_diameter_mm,
            }
        )
    if machine.system_type == IrrigationSystemType.LINEAR_MOVE:
        metrics.update(
            {
                "machine_length_m": machine.machine_length_m,
                "travel_length_m": machine.travel_length_m,
            }
        )
    return metrics


def _reservoir_run_forecast(
    req: ReservoirBoosterNetworkRequest,
    duty_rates_m3_h: list[float],
) -> dict[str, float | None]:
    """Constant-rate requested-run projection, not a measured or authorized operation."""
    # Use each original decimal rate before any floating-point sum/subtraction.
    # Scaling by the positive duty flow avoids rounding a runtime quotient;
    # exact ratios also avoid a decimal-context precision cutoff. Display
    # rounding must never turn a real deficit into a feasible requested run.
    duty_flow = sum(Fraction(str(rate)) for rate in duty_rates_m3_h)
    inflow = sum(Fraction(str(well.available_flow_m3_h)) for well in req.wells if well.enabled)
    losses = Fraction(str(req.reservoir.evaporation_loss_m3_h)) + Fraction(
        str(req.reservoir.seepage_loss_m3_h)
    )
    scaled_end = Fraction(str(req.reservoir.current_volume_m3)) * duty_flow + (
        inflow - duty_flow - losses
    ) * Fraction(str(req.required_gross_volume_m3))
    scaled_minimum = Fraction(str(req.reservoir.minimum_operating_volume_m3)) * duty_flow
    feasible = scaled_end >= scaled_minimum
    try:
        unconstrained_end = float(scaled_end / duty_flow)
        shortfall = float(max(0, scaled_minimum - scaled_end) / duty_flow)
    except OverflowError as exc:
        raise ValueError("reservoir projection exceeds numeric range") from exc
    excess = max(0.0, unconstrained_end - req.reservoir.capacity_m3)
    if not all(math.isfinite(value) for value in (unconstrained_end, shortfall, excess)):
        raise ValueError("reservoir projection exceeds numeric range")
    return {
        "forecast_end_volume_m3": (
            round(min(req.reservoir.capacity_m3, unconstrained_end), 4) if feasible else None
        ),
        "forecast_excess_inflow_m3": round(excess, 4),
        "forecast_shortfall_to_minimum_m3": round(shortfall, 4),
    }


def calculate_reservoir_booster_network(
    req: ReservoirBoosterNetworkRequest,
) -> ReservoirBoosterNetworkResult:
    machines = list(req.irrigation_machines)
    legacy_mode = False
    if not machines and req.pivots:
        machines = [_legacy_pivot_as_machine(p) for p in req.pivots]
        legacy_mode = True
    enabled = [m for m in machines if m.enabled]
    requested_ids = req.requested_machine_ids or (req.requested_pivot_ids if legacy_mode else [])
    selected = [m for m in enabled if m.machine_id in requested_ids] if requested_ids else []

    if req.hourly_scenario and (
        len(selected) > 1 or any(m.field_id != req.field_id for m in selected)
    ):
        raise ValueError("hourly serial main supports one field and one terminal machine")
    machine_mode = "selected" if selected else "none"
    duty_rates_m3_h = (
        [m.design_flow_m3_h for m in selected] if selected else [req.booster.design_flow_m3_h]
    )
    duty_flow_m3_h = sum(duty_rates_m3_h)
    terminal_head_m = max(
        (m.required_inlet_pressure_bar * 10.19716213 for m in selected), default=0.0
    )

    segment_results: list[dict[str, Any]] = []
    network_head_m = 0.0
    warnings: list[str] = []
    blockers: list[str] = []
    for segment in req.segments:
        velocity, loss = _segment_hazen_loss_m(duty_flow_m3_h, segment)
        network_head_m += loss
        if velocity > 2.0:
            warnings.append(f"SEGMENT_VELOCITY_HIGH:{segment.segment_id}")
        if velocity < 0.5:
            warnings.append(f"SEGMENT_VELOCITY_LOW:{segment.segment_id}")
        segment_results.append(
            {
                "segment_id": segment.segment_id,
                "from_node": segment.from_node,
                "to_node": segment.to_node,
                "flow_m3_h": round(duty_flow_m3_h, 4),
                "velocity_m_s": round(velocity, 4),
                "head_change_m": round(loss, 4),
                "pressure_drop_bar": round(loss / 10.19716213, 4),
            }
        )

    # System-specific consistency checks are advisory unless they invalidate declared capacity.
    for machine in selected:
        if (
            machine.system_type == IrrigationSystemType.DRIP
            and machine.emitter_count
            and machine.emitter_flow_lph
        ):
            aggregate = machine.emitter_count * machine.emitter_flow_lph / 1000.0
            if abs(aggregate - machine.design_flow_m3_h) / machine.design_flow_m3_h > 0.15:
                warnings.append(f"DRIP_EMITTER_FLOW_MISMATCH:{machine.machine_id}")
        if (
            machine.system_type == IrrigationSystemType.SPRINKLER
            and machine.sprinkler_count
            and machine.sprinkler_flow_m3_h
        ):
            aggregate = machine.sprinkler_count * machine.sprinkler_flow_m3_h
            if abs(aggregate - machine.design_flow_m3_h) / machine.design_flow_m3_h > 0.15:
                warnings.append(f"SPRINKLER_FLOW_MISMATCH:{machine.machine_id}")
        if (
            machine.system_type == IrrigationSystemType.REEL
            and machine.hose_internal_diameter_mm is None
        ):
            warnings.append(f"REEL_HOSE_DIAMETER_UNKNOWN:{machine.machine_id}")

    required_head_m = max(
        req.booster.suction_loss_m + network_head_m + terminal_head_m + req.safety_margin_m, 0.0
    )
    hydraulic_power_kw = 9.80665 * (duty_flow_m3_h / 3600.0) * required_head_m
    input_power_kw = hydraulic_power_kw / (
        req.booster.pump_efficiency * req.booster.motor_efficiency
    )
    if duty_flow_m3_h > req.booster.design_flow_m3_h + 1e-9:
        blockers.append("BOOSTER_DESIGN_FLOW_EXCEEDED")
    if req.booster.design_head_m is not None and required_head_m > req.booster.design_head_m + 1e-9:
        blockers.append("BOOSTER_DESIGN_HEAD_EXCEEDED")
    if (
        req.booster.installed_motor_power_kw is not None
        and input_power_kw > req.booster.installed_motor_power_kw + 1e-9
    ):
        blockers.append("BOOSTER_MOTOR_POWER_INSUFFICIENT")

    well_inflow = sum(w.available_flow_m3_h for w in req.wells if w.enabled)
    passive_losses = req.reservoir.evaporation_loss_m3_h + req.reservoir.seepage_loss_m3_h
    net_change_m3_h = well_inflow - duty_flow_m3_h - passive_losses
    if not all(math.isfinite(value) for value in (well_inflow, passive_losses, net_change_m3_h)):
        raise ValueError("reservoir projection exceeds numeric range")
    usable_volume = req.reservoir.current_volume_m3 - req.reservoir.minimum_operating_volume_m3
    hours_to_min = (
        None
        if net_change_m3_h >= 0
        else usable_volume / abs(net_change_m3_h)
        if usable_volume > 0
        else 0.0
    )
    runtime_h = req.required_gross_volume_m3 / duty_flow_m3_h
    # Requested constant-duty electrical energy for this booster only.
    # This is a sizing estimate even if water or equipment constraints block the run.
    requested_booster_energy_kwh = input_power_kw * runtime_h
    if not math.isfinite(requested_booster_energy_kwh):
        raise ValueError("requested booster energy exceeds numeric range")
    reservoir_forecast = _reservoir_run_forecast(req, duty_rates_m3_h)
    # Use the same reserve-boundary decision as the forecast. A separate time
    # tolerance can otherwise label a real volume shortfall as a passing run.
    if reservoir_forecast["forecast_end_volume_m3"] is None:
        blockers.append("RESERVOIR_VOLUME_INSUFFICIENT_FOR_REQUESTED_RUNTIME")
    if req.reservoir.current_volume_m3 <= req.reservoir.minimum_operating_volume_m3:
        blockers.append("RESERVOIR_AT_OR_BELOW_MINIMUM_LEVEL")

    scenarios: list[dict[str, Any]] = []
    for machine in enabled:
        scenarios.append(
            {
                "scenario": f"machine:{machine.machine_id}",
                "machine_ids": [machine.machine_id],
                "system_types": [machine.system_type.value],
                "combined_flow_m3_h": machine.design_flow_m3_h,
                "booster_flow_ok": machine.design_flow_m3_h <= req.booster.design_flow_m3_h,
            }
        )
    if len(enabled) > 1:
        combined = sum(m.design_flow_m3_h for m in enabled)
        scenarios.append(
            {
                "scenario": "all_enabled_machines",
                "machine_ids": [m.machine_id for m in enabled],
                "system_types": [m.system_type.value for m in enabled],
                "combined_flow_m3_h": combined,
                "booster_flow_ok": combined <= req.booster.design_flow_m3_h,
            }
        )

    status = (
        QualityStatus.FAIL
        if blockers
        else (QualityStatus.DEGRADED if warnings else QualityStatus.PASS)
    )
    selected_payload = [_machine_metrics(m) for m in selected]
    selected_pivots = [
        m for m in selected_payload if m["system_type"] == IrrigationSystemType.CENTER_PIVOT.value
    ]
    payload = {
        "tenant_id": req.tenant_id,
        "field_id": req.field_id,
        "season_id": req.season_id,
        "machine_mode": machine_mode,
        "selected_machine_ids": [m.machine_id for m in selected],
        "selected_system_types": [m.system_type.value for m in selected],
        "duty_flow_m3_h": duty_flow_m3_h,
        "required_head_m": required_head_m,
        "reservoir_net_change_m3_h": net_change_m3_h,
        "requested_runtime_h": runtime_h,
        "reservoir_forecast": reservoir_forecast,
        "booster_input_power_kw": input_power_kw,
        "requested_booster_energy_kwh": requested_booster_energy_kwh,
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
    }
    diagnostics = {}
    if req.hourly_scenario is not None:
        diagnostics["hourly_scenario"] = simulate_hours(req, duty_flow_m3_h, required_head_m)
        payload["hourly_inputs"] = req.hourly_scenario.model_dump(mode="json")
    elif any(w.pumping_test for w in req.wells):
        diagnostics["pumping_tests"] = {
            w.well_id: w.pumping_test.result() for w in req.wells if w.pumping_test
        }
    if diagnostics:
        payload["planning_diagnostics"] = diagnostics
    return ReservoirBoosterNetworkResult(
        status=status,
        machine_mode=machine_mode,
        selected_machines=selected_payload,
        pivot_mode="selected" if selected_pivots else "none",
        selected_pivots=selected_pivots,
        reservoir_balance={
            **diagnostics,
            "well_inflow_m3_h": round(well_inflow, 4),
            "booster_outflow_m3_h": round(duty_flow_m3_h, 4),
            "passive_losses_m3_h": round(passive_losses, 4),
            "net_change_m3_h": round(net_change_m3_h, 4),
            "usable_volume_m3": round(usable_volume, 4),
            "hours_to_minimum": None if hours_to_min is None else round(hours_to_min, 4),
            "requested_runtime_h": round(runtime_h, 4),
            **reservoir_forecast,
        },
        booster={
            "required_flow_m3_h": round(duty_flow_m3_h, 4),
            "required_head_m": round(required_head_m, 4),
            "required_pressure_bar": round(required_head_m / 10.19716213, 4),
            "hydraulic_power_kw": round(hydraulic_power_kw, 4),
            "input_power_kw": round(input_power_kw, 4),
            "requested_energy_kwh": round(requested_booster_energy_kwh, 4),
            "design_flow_m3_h": req.booster.design_flow_m3_h,
            "design_head_m": req.booster.design_head_m,
            "installed_motor_power_kw": req.booster.installed_motor_power_kw,
        },
        segments=segment_results,
        scenarios=scenarios,
        warnings=sorted(set(warnings)),
        blocking_constraints=sorted(set(blockers)),
        content_digest=_digest(payload),
    )


class ManualIrrigationIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    season_id: str = Field(min_length=1, max_length=128)
    system_id: str = Field(min_length=1, max_length=128)
    irrigated_area_ha: StrictFloat | StrictInt = Field(gt=0, allow_inf_nan=False)
    application_efficiency: StrictFloat | StrictInt = Field(gt=0, le=1, allow_inf_nan=False)
    source_reference: str = Field(min_length=3, max_length=500)
    observed_at: datetime
    valid_from: datetime
    valid_until: datetime

    @model_validator(mode="after")
    def explicit_source_and_window(self):
        if not self.system_id.strip() or not self.source_reference.strip():
            raise ValueError("system and source reference must be explicit")
        for value in (self.observed_at, self.valid_from, self.valid_until):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("source and window timestamps need timezone")
        now = datetime.now(UTC)
        if self.observed_at > now or self.valid_until <= now or self.valid_until <= self.valid_from:
            raise ValueError("source date or execution window invalid")
        if self.observed_at > self.valid_from:
            raise ValueError("source observed after execution starts")
        return self


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
            default=str,
        ).encode()
    ).hexdigest()


def build_manual_source(
    *,
    intent: ManualIrrigationIntent,
    tenant_id: str,
    field_id: str,
    season_id: str,
    canonical: dict,
    applied_status: str | None,
    recommendation: dict,
    weather: dict,
    et0: dict,
) -> dict:
    """No default area, efficiency, water, approval, or equipment selection."""
    if intent.season_id != season_id:
        raise ValueError("manual_season_changed")
    if (
        canonical.get("tenant_id") != tenant_id
        or canonical.get("field_id") != field_id
        or canonical.get("season_id") != season_id
    ):
        raise ValueError("manual_water_scope_mismatch")
    if canonical.get("operational_eligible") is not True or applied_status != "recorded":
        raise ValueError("manual_water_not_operational_or_applied_unknown")
    if recommendation.get("should_irrigate") is not True or recommendation.get(
        "requires_expert_review"
    ):
        raise ValueError("manual_recommendation_not_eligible")
    net = recommendation.get("target_refill_mm")
    if (
        isinstance(net, bool)
        or not isinstance(net, (int, float))
        or not math.isfinite(net)
        or net <= 0
    ):
        raise ValueError("manual_net_target_unresolved")
    water_until = canonical.get("valid_until")
    if not isinstance(water_until, str) or intent.valid_until > datetime.fromisoformat(water_until):
        raise ValueError("manual_window_exceeds_water_evidence_validity")
    if intent.valid_until <= datetime.now(UTC):
        raise ValueError("manual_window_expired")
    specification = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "system_id": intent.system_id,
        "irrigated_area_ha": float(intent.irrigated_area_ha),
        "application_efficiency": float(intent.application_efficiency),
        "evidence_level": "user_declared",
        "source_reference": intent.source_reference,
        "observed_at": intent.observed_at.isoformat(),
    }
    water = _as_postgres_returns_it(
        {
            "canonical": canonical,
            "applied_water_status": applied_status,
            "weather": weather,
            "et0": et0,
        }
    )
    gross = net / intent.application_efficiency
    volume = gross * intent.irrigated_area_ha * 10
    if not math.isfinite(gross) or not math.isfinite(volume):
        raise ValueError("manual_plan_quantity_overflow")
    return {
        "schema_version": "manual-irrigation-source/v1",
        "field_id": field_id,
        "season_id": season_id,
        "system_id": intent.system_id,
        "net_depth_mm": net,
        "target_depth_mm": gross,
        "target_volume_m3": volume,
        "application_efficiency": float(intent.application_efficiency),
        "irrigated_area_ha": float(intent.irrigated_area_ha),
        "specification_digest": digest(specification),
        "specification": specification,
        "water_truth_digest": digest(water),
        "water_truth": water,
        "valid_from": intent.valid_from.isoformat(),
        "valid_until": intent.valid_until.isoformat(),
    }


# ── Automatic run (ADR-0060): the numbers a person signs before a valve may ever open. ──
# decision-service recomputes them with its own code (persistence._automatic_run_expected).


class AutomaticIrrigationIntent(BaseModel):
    """What the operator states: the season and the window. Every number comes from records."""

    model_config = ConfigDict(extra="forbid")
    season_id: str = Field(min_length=1, max_length=128)
    valid_from: datetime
    valid_until: datetime

    @model_validator(mode="after")
    def explicit_window(self):
        if not self.season_id.strip():
            raise ValueError("season must be explicit")
        if any(
            v.tzinfo is None or v.utcoffset() is None for v in (self.valid_from, self.valid_until)
        ):
            raise ValueError("window timestamps need timezone")
        if self.valid_until <= datetime.now(UTC) or self.valid_until <= self.valid_from:
            raise ValueError("execution window invalid")
        return self


def _as_postgres_returns_it(value: Any) -> Any:
    """The same evidence with its numbers as jsonb gives them back, so that its digest holds.

    jsonb has no -0.0 and writes 1e16 without a point. Everything else comes back as it was.
    """
    if isinstance(value, dict):
        return {key: _as_postgres_returns_it(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_as_postgres_returns_it(item) for item in value]
    if isinstance(value, float) and math.isfinite(value):
        return int(value) if abs(value) >= 1e16 else value + 0.0  # -0.0 + 0.0 is 0.0
    return value


def _sealed(evidence: dict, keys: frozenset[str]) -> dict:
    """What the contract names of this evidence. decision-service refuses any other key."""
    return _as_postgres_returns_it({key: evidence[key] for key in evidence if key in keys})


def _positive_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except OverflowError:
        return False


def automatic_run_numbers(
    *,
    net_depth_mm: float,
    application_efficiency: float,
    irrigated_area_ha: float,
    flow_m3_h: float,
    soak_sec: int | None,
    window_sec: int,
) -> dict:
    """Net depth to gross, volume, and equal openings of whole seconds; or a named refusal.

    Rounding rule: the time is cut DOWN to whole seconds and shared equally, so the openings can
    fall short of the approved volume (by less than one second each, stated in
    ``volume_shortfall_m3``) and can never exceed it. The arithmetic is exact on the decimal
    values as written: 51.2 / 0.8 is 64, not 64.00000000000001.
    """
    amounts = (net_depth_mm, application_efficiency, irrigated_area_ha, flow_m3_h)
    if not all(_positive_number(value) for value in amounts):
        raise ValueError("automatic_run_number_invalid")
    if soak_sec is not None and (type(soak_sec) is not int or soak_sec < 0):
        raise ValueError("automatic_soak_invalid")
    net, efficiency, area, flow = (Fraction(repr(value)) for value in amounts)
    gross = net / efficiency
    volume = gross * area * 10  # 1 mm on 1 ha is 10 m3
    try:
        depth_mm, volume_m3 = float(gross), float(volume)
    except OverflowError:
        raise ValueError("automatic_run_number_invalid") from None
    open_sec = math.floor(volume * 3600 / flow)
    if open_sec < 1:
        raise ValueError(automatic_run.RUN_TOO_SHORT)
    count = math.ceil(Fraction(open_sec, automatic_run.MAX_OPEN_DURATION_SEC))
    each = open_sec // count
    if count * each > window_sec:
        raise ValueError(automatic_run.RUN_DOES_NOT_FIT_WINDOW)
    if count == 1:
        soak_sec = None
    elif soak_sec is None:
        raise ValueError(automatic_run.SOAK_MISSING)
    run_sec = count * each + (count - 1) * (soak_sec or 0)
    if run_sec > window_sec:
        raise ValueError(automatic_run.RUN_DOES_NOT_FIT_WINDOW)
    planned = count * each * flow / 3600
    return {
        "target_depth_mm": depth_mm,
        "target_volume_m3": volume_m3,
        "opening_count": count,
        "opening_duration_sec": each,
        "soak_sec": soak_sec,
        "run_duration_sec": run_sec,
        "planned_volume_m3": float(planned),
        "volume_shortfall_m3": float(volume - planned),
    }


def _aware(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return moment if moment.utcoffset() is not None else None


def _single_valve(valves: list[dict]) -> tuple[str, str]:
    """(valve, its actuator): exactly one valve on the field, moved by an actuator of its own."""
    if not valves:
        raise ValueError("automatic_valve_unknown")
    if len(valves) > 1:
        raise ValueError("automatic_valve_not_single")
    device_id = str(valves[0].get("device_id") or "").strip()
    if not device_id:
        raise ValueError("automatic_valve_has_no_actuator")
    if valves[0].get("valves_on_device") != 1:
        raise ValueError("automatic_actuator_moves_other_valves")
    return str(valves[0]["valve_id"]), device_id


def _named(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _metered_flow(evidence: dict) -> Fraction | None:
    """A verified run whose volume a meter read, over its minutes, when it was long enough."""
    volume, minutes = evidence.get("volume_m3"), evidence.get("runtime_minutes")
    if (
        evidence.get("volume_quality") != automatic_run.FLOW_VOLUME_QUALITY
        or not all(_positive_number(value) for value in (volume, minutes))
        or volume < automatic_run.FLOW_RUN_MIN_M3
        or minutes < automatic_run.FLOW_RUN_MIN_MINUTES
    ):
        return None
    return Fraction(repr(volume)) * 60 / Fraction(repr(minutes))


def _tested_flow(evidence: dict) -> Fraction | None:
    """A commissioning test that somebody else approved, inside plausible limits."""
    if not all(
        _named(evidence.get(key)) for key in ("test_id", "recorded_by", "approved_by")
    ) or same_actor(evidence["recorded_by"], evidence["approved_by"]):
        return None
    return tested_flow_m3_h(evidence.get("volume_m3"), evidence.get("duration_sec"))


_FLOW_OF = {"metered_run": _metered_flow, "commissioning_test": _tested_flow}


def _proven_flow_m3_h(
    evidence: dict | None,
    field_id: str,
    valve_id: str,
    device_id: str,
    now: datetime,
    until: datetime,
) -> float:
    """The flow this very valve showed under a meter or in a test; a design flow proves nothing."""
    evidence = evidence or {}
    kind, measured_at = evidence.get("kind"), _aware(evidence.get("measured_at"))
    if (
        kind not in automatic_run.FLOW_EVIDENCE_MAX_AGE_DAYS
        or evidence.get("field_id") != field_id
        or evidence.get("valve_id") != valve_id
        or evidence.get("actuator_device_id") != device_id
        or measured_at is None
        or measured_at > now
        or (flow := _FLOW_OF[kind](evidence)) is None
    ):
        raise ValueError("automatic_valve_flow_unproven")
    if until > measured_at + timedelta(days=automatic_run.FLOW_EVIDENCE_MAX_AGE_DAYS[kind]):
        raise ValueError(automatic_run.FLOW_EVIDENCE_STALE)
    try:
        return float(flow)
    except OverflowError:
        raise ValueError("automatic_valve_flow_unproven") from None


def _soak_seconds(evidence: dict | None, field_id: str, now: datetime) -> int | None:
    """The soak an agronomist set for this field. None when nobody did: there is no default."""
    if evidence is None:
        return None
    set_at, soak_sec = _aware(evidence.get("set_at")), evidence.get("soak_sec")
    if (
        evidence.get("field_id") != field_id
        or not all(_named(evidence.get(key)) for key in ("record_id", "set_by"))
        or set_at is None
        or set_at > now
        or type(soak_sec) is not int
        or not 0 <= soak_sec <= automatic_run.MAX_SOAK_SEC
    ):
        raise ValueError("automatic_soak_invalid")
    return soak_sec


def _automatic_window_seconds(intent: AutomaticIrrigationIntent, water_until, now: datetime) -> int:
    """Whole seconds still available for the run, inside every limit on the window."""
    until = _aware(water_until)
    if until is None or intent.valid_until > until:
        raise ValueError("automatic_window_exceeds_water_evidence_validity")
    if intent.valid_until <= now:
        raise ValueError("automatic_window_expired")
    if intent.valid_until - intent.valid_from > timedelta(seconds=automatic_run.MAX_WINDOW_SEC):
        raise ValueError(automatic_run.WINDOW_TOO_LONG)
    return math.floor((intent.valid_until - max(intent.valid_from, now)).total_seconds())


def build_automatic_source(
    *,
    intent: AutomaticIrrigationIntent,
    tenant_id: str,
    field_id: str,
    season_id: str,
    canonical: dict,
    applied_status: str | None,
    recommendation: dict,
    weather: dict,
    et0: dict,
    equipment: dict,
) -> dict:
    """The sealed ``automatic_execution_source``, or ``ValueError`` naming what is missing.

    ``equipment`` is what the records hold (``irrigation_state_guard.recorded_run_equipment``):
    efficiency, area, the field's valves, the valve's flow evidence and the field's soak. Nothing
    here has a default.
    """
    now = datetime.now(UTC)
    if intent.season_id != season_id:
        raise ValueError("automatic_season_changed")
    if any(
        canonical.get(key) != value
        for key, value in (
            ("tenant_id", tenant_id),
            ("field_id", field_id),
            ("season_id", season_id),
        )
    ):
        raise ValueError("automatic_water_scope_mismatch")
    if canonical.get("operational_eligible") is not True or applied_status != "recorded":
        raise ValueError("automatic_water_not_operational_or_applied_unknown")
    if recommendation.get("should_irrigate") is not True or recommendation.get(
        "requires_expert_review"
    ):
        raise ValueError("automatic_recommendation_not_eligible")
    net = recommendation.get("target_refill_mm")
    if not _positive_number(net):
        raise ValueError("automatic_net_depth_unresolved")
    efficiency = equipment.get("application_efficiency")
    if not _positive_number(efficiency) or efficiency > 1:
        raise ValueError("automatic_application_efficiency_unknown")
    if efficiency < MIN_APPLICATION_EFFICIENCY:
        raise ValueError("automatic_application_efficiency_implausible")
    if (recommendation.get("application") or {}).get("application_efficiency") != efficiency:
        raise ValueError("automatic_application_efficiency_changed")
    area = equipment.get("irrigated_area_ha")
    if not _positive_number(area):
        raise ValueError("automatic_field_area_unknown")
    window_sec = _automatic_window_seconds(intent, canonical.get("valid_until"), now)
    valve_id, device_id = _single_valve(equipment.get("valves") or [])
    flow_evidence, soak = equipment.get("flow_evidence"), equipment.get("soak_evidence")
    until = intent.valid_until
    flow = _proven_flow_m3_h(flow_evidence, field_id, valve_id, device_id, now, until)
    flow_evidence = _sealed(flow_evidence, automatic_run.FLOW_EVIDENCE_KEYS[flow_evidence["kind"]])
    run = automatic_run_numbers(
        net_depth_mm=net,
        application_efficiency=efficiency,
        irrigated_area_ha=area,
        flow_m3_h=flow,
        soak_sec=_soak_seconds(soak, field_id, now),
        window_sec=window_sec,
    )
    # A single opening uses no soak, so none is sealed as if it did.
    soak = None if run["soak_sec"] is None else _sealed(soak, automatic_run.SOAK_EVIDENCE_KEYS)
    bodies = {"canonical": canonical, "weather": weather, "et0": et0}
    water = {"applied_water_status": applied_status} | {
        name: _sealed(body, automatic_run.WATER_TRUTH_KEYS[name]) for name, body in bodies.items()
    }
    return {
        "schema_version": automatic_run.SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "net_depth_mm": net,
        "application_efficiency": efficiency,
        "efficiency_source": automatic_run.EFFICIENCY_SOURCE,
        "irrigated_area_ha": area,
        "area_source": automatic_run.AREA_SOURCE,
        "valve_id": valve_id,
        "actuator_device_id": device_id,
        "proven_flow_m3_h": flow,
        **run,
        "valid_from": intent.valid_from.isoformat(),
        "valid_until": intent.valid_until.isoformat(),
        "flow_evidence": flow_evidence,
        "flow_evidence_digest": digest(flow_evidence),
        "soak_evidence": soak,
        "soak_evidence_digest": None if soak is None else digest(soak),
        "water_truth": water,
        "water_truth_digest": digest(water),
    }


def manual_canonical_snapshot(
    canonical: dict, season_id: str, declared_season_id: str, max_age_hours: float
) -> dict:
    """Bind the manual window to the already resolved canonical ledger and active season."""
    from api.water_ledger_compute import ledger_day_start

    canonical = dict(canonical)
    begun = ledger_day_start(date.fromisoformat(canonical["ledger_date"])).astimezone(UTC)
    canonical["valid_until"] = (begun + timedelta(hours=max_age_hours)).isoformat()
    if season_id != declared_season_id or canonical["season_id"] != season_id:
        raise ValueError("manual_season_changed")
    return canonical


def manual_canonical_location(canonical: dict) -> tuple[float, float, float]:
    """Return only explicitly evidenced coordinates/elevation; never default them."""
    location = canonical.get("evidence", {}).get("location", {})
    elevation = location.get("elevation_m")
    if (
        isinstance(elevation, bool)
        or not isinstance(elevation, (int, float))
        or not math.isfinite(elevation)
    ):
        raise ValueError("manual_elevation_evidence_missing")
    latitude, longitude = location.get("lat"), location.get("lon")
    if (
        any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in (latitude, longitude)
        )
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        raise ValueError("manual_coordinates_evidence_missing")
    return latitude, longitude, elevation


def validate_manual_weather_date(weather: dict, today: date) -> None:
    """Check dated server weather rather than inventing a day-of-year."""
    try:
        weather_date = date.fromisoformat(weather.get("valid_time"))
    except (TypeError, ValueError) as exc:
        raise ValueError("manual_weather_date_missing") from exc
    if weather_date != today or weather.get("day_of_year") != weather_date.timetuple().tm_yday:
        raise ValueError("manual_weather_date_stale_or_inconsistent")


def missing_manual_plan_constraints(constraints: dict) -> list[str]:
    """List absent approved manual-plan storage inputs in stable response order."""
    required = (
        "field_id",
        "season_id",
        "system_id",
        "target_depth_mm",
        "target_volume_m3",
        "water_truth_digest",
    )
    return [key for key in required if constraints.get(key) in (None, "")]


def manual_plan_window_and_quantities(
    start: str, end: str, constraints: dict, plan_digest: str
) -> tuple[datetime, datetime, float, float]:
    """Parse already approved manual-plan storage values, preserving strict HTTP-boundary checks."""
    try:
        planned_start = datetime.fromisoformat(start.replace("Z", "+00:00"))
        planned_end = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if (
            planned_start.tzinfo is None
            or planned_end.tzinfo is None
            or planned_end <= planned_start
        ):
            raise ValueError("invalid plan window")
    except ValueError as exc:
        raise ValueError("timezone-aware ordered plan window required") from exc
    for key in ("plan_digest", "water_truth_digest"):
        value = plan_digest if key == "plan_digest" else str(constraints["water_truth_digest"])
        if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
            raise ValueError(f"{key} must be lowercase sha256")
    try:
        target_depth = float(constraints["target_depth_mm"])
        target_volume = float(constraints["target_volume_m3"])
    except (TypeError, ValueError) as exc:
        raise ValueError("target depth/volume must be numeric") from exc
    if (
        isinstance(constraints["target_depth_mm"], bool)
        or isinstance(constraints["target_volume_m3"], bool)
        or not math.isfinite(target_depth)
        or not math.isfinite(target_volume)
        or target_depth <= 0
        or target_volume <= 0
    ):
        raise ValueError("target depth/volume must be positive")
    return planned_start, planned_end, target_depth, target_volume


def manual_source_args(
    result: dict[str, Any],
    req: Any,
    user: Any,
    decision_id: str,
    plan_digest: str,
    requested: tuple[datetime, datetime, float, float],
) -> tuple[Any, ...]:
    """Build the manual execution source row from the owner's stored plan, not the request.

    The decision service echoes the persisted manual plan. The request must match it field for
    field, and the stored window must reproduce the requested quantities; otherwise
    ``ValueError`` (the BFF answers 503). The row's actor is the plan's original creator.
    """
    source = result.get("manual_plan_source")
    c = req.constraints
    if not (
        result.get("tenant_id") == str(user.tenant_id)
        and isinstance(result.get("created_by"), str)
        and bool(result["created_by"].strip())
        and (result.get("replay") is True or result["created_by"] == str(user.user_id))
        and isinstance(source, dict)
        and source.get("operation_type") == req.operation_type.strip().lower()
        and source.get("constraints") == c
        and source.get("safety_conditions") == req.safety_conditions
        and "weather_window_reference" in source
        and source["weather_window_reference"] == req.weather_window_reference
        and isinstance(source.get("planned_start"), str)
        and isinstance(source.get("planned_end"), str)
    ):
        raise ValueError("authoritative manual plan readback mismatch")
    c = source["constraints"]
    try:
        stored = manual_plan_window_and_quantities(
            source["planned_start"], source["planned_end"], c, plan_digest
        )
    except ValueError as exc:
        raise ValueError("invalid authoritative manual plan window") from exc
    if stored != requested:
        raise ValueError("authoritative manual plan window mismatch")
    planned_start, planned_end, target_depth, target_volume = stored
    return (
        str(user.tenant_id),
        result["execution_plan_id"],
        decision_id,
        result["review_id"],
        result["candidate_lineage_id"],
        str(c["field_id"]),
        str(c["season_id"]),
        str(c["system_id"]),
        target_depth,
        target_volume,
        c.get("nominal_flow_m3_h"),
        planned_start,
        planned_end,
        str(c["water_truth_digest"]),
        plan_digest,
        json.dumps(
            {
                "constraints": c,
                "safety_conditions": source["safety_conditions"],
                "weather_window_reference": source["weather_window_reference"],
            },
            default=str,
        ),
        str(result["created_by"]),
    )


class EngineeringCalculationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specification: IrrigationSystemSpecification
    water_demand: WaterDemandInput
