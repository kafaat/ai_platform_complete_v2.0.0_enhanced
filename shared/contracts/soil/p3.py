"""Governed P3 contracts: mobile imaging, analog fields, drainage and reclamation."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from .drainage_design import CompactionSurvey, DrainSpacingScenario, LandQualityScenario


class MobileImageQuality(BaseModel):
    blur_score: float = Field(ge=0, le=1)
    exposure_score: float = Field(ge=0, le=1)
    shadow_fraction: float = Field(ge=0, le=1)
    reference_card_detected: bool
    scale_marker_detected: bool
    gps_accuracy_m: float = Field(gt=0)


class SoilVisualPrediction(BaseModel):
    salt_crust_probability: float = Field(ge=0, le=1)
    surface_crack_probability: float = Field(ge=0, le=1)
    coarse_fragment_probability: float = Field(ge=0, le=1)
    waterlogging_probability: float = Field(ge=0, le=1)
    color_class: str | None = None
    segmentation_confidence: float = Field(ge=0, le=1)


class MobileSoilImageRequest(BaseModel):
    tenant_id: str
    field_id: str
    image_id: str = Field(default_factory=lambda: f"simg_{uuid4().hex}")
    object_uri: str
    captured_at: datetime
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    depth_cm: float = Field(ge=0, le=500)
    surface_moisture_state: Literal["dry", "moist", "wet", "unknown"]
    quality: MobileImageQuality
    prediction: SoilVisualPrediction
    model_version: str = "soil-vision-v1"
    reviewer_id: str | None = None
    review_status: Literal["not_required", "pending", "approved", "rejected"] = "not_required"


class SoilVisualObservation(BaseModel):
    visual_observation_id: str = Field(default_factory=lambda: f"svo_{uuid4().hex}")
    tenant_id: str
    field_id: str
    image_id: str
    object_uri: str
    captured_at: datetime
    depth_cm: float
    quality_gate_passed: bool
    quality_reasons: list[str]
    review_required: bool
    review_status: str
    accepted_predictions: dict[str, float | str]
    blocked_use: list[str]
    evidence_class: Literal["field_observed"] = "field_observed"
    confidence: float = Field(ge=0, le=1)
    provenance: dict


class AnalogFieldCandidate(BaseModel):
    field_id: str
    tenant_group: str | None = None
    terrain: dict[str, float] = {}
    climate: dict[str, float] = {}
    soilgrids: dict[str, float] = {}
    spectral: dict[str, float] = {}
    crop_history: dict[str, float] = {}
    irrigation_water: dict[str, float] = {}
    trusted_properties: dict[str, float]
    evidence_quality: float = Field(ge=0, le=1)


class AnalogFieldRequest(BaseModel):
    tenant_id: str
    field_id: str
    target_features: dict[str, dict[str, float]]
    candidates: list[AnalogFieldCandidate]
    requested_properties: list[str]
    model_version: str = "analog-fields-v1"
    minimum_cohort_size: int = Field(default=3, ge=2, le=50)
    max_candidates: int = Field(default=8, ge=2, le=50)
    max_distance: float = Field(default=0.65, gt=0, le=2)


class AnalogPropertyEstimate(BaseModel):
    property_name: str
    estimated_value: float | None
    uncertainty: float = Field(ge=0, le=1)
    cohort_size: int
    status: Literal["estimated", "insufficient_cohort", "out_of_domain"]


class AnalogFieldProduct(BaseModel):
    product_id: str = Field(default_factory=lambda: f"afp_{uuid4().hex}")
    tenant_id: str
    field_id: str
    model_version: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    anonymized_cohort: list[dict]
    estimates: list[AnalogPropertyEstimate]
    out_of_domain: bool
    blocked_use: list[str]
    provenance: dict


class DrainageAssessmentRequest(BaseModel):
    tenant_id: str
    field_id: str
    geometry_hash: str
    assessment_version: str = "drainage-v1"
    natural_outlet_score: float = Field(ge=0, le=1)
    water_table_depth_m: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    impermeable_layer_depth_m: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    depression_fraction: float = Field(ge=0, le=1)
    mean_drainage_gradient_pct: float = Field(ge=0, allow_inf_nan=False)
    ksat_mm_h: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    flood_risk: float = Field(ge=0, le=1)
    wadi_risk: float = Field(ge=0, le=1)
    salinity_persistence: float = Field(ge=0, le=1)
    surveyed_elevations: bool = False
    spacing_scenario: DrainSpacingScenario | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    compaction_survey: CompactionSurvey | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DrainageAssessmentProduct(BaseModel):
    product_id: str = Field(default_factory=lambda: f"dap_{uuid4().hex}")
    tenant_id: str
    field_id: str
    geometry_hash: str
    assessment_version: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    drainage_need: Literal["none", "monitor", "surface", "subsurface", "combined"]
    waterlogging_risk: float = Field(ge=0, le=1)
    engineering_confidence: float = Field(ge=0, le=1)
    prerequisites: list[str]
    recommendations: list[str]
    blocked_actions: list[str]
    provenance: dict
    # Evidence gaps that bound how far the screening result can be trusted
    # (e.g. ``water_table_depth_unknown``).  Defaulted so payloads stored
    # before this field existed still validate.
    limitations: list[str] = Field(default_factory=list)


class GypsumScenarioInput(BaseModel):
    """Explicit, unapproved planning inputs for a theoretical gypsum estimate."""

    input_basis: Literal["synthetic", "operator_supplied"]
    source_ref: str = Field(min_length=1, max_length=500, pattern=r"\S")
    cec_cmolc_kg: float = Field(gt=0, allow_inf_nan=False, strict=True)
    esp_target_pct: float = Field(ge=0, le=100, strict=True)
    depth_m: float = Field(gt=0, le=3, strict=True)
    bulk_density_t_m3: float = Field(ge=0.5, le=2.65, strict=True)
    purity: float = Field(gt=0, le=1, strict=True)
    exchange_efficiency_factor: float = Field(ge=1, le=2, strict=True)


class LandCapabilityScenarioInput(BaseModel):
    """Explicit indicative screening inputs; never a local adoption record."""

    input_basis: Literal["synthetic", "operator_supplied"]
    source_ref: str = Field(min_length=1, max_length=500, pattern=r"\S")
    slope_pct: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    effective_depth_cm: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    ece_ds_m: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)
    ec_method: Literal["saturation_extract_25c"] | None = None
    esp_pct: float | None = Field(default=None, ge=0, le=100, strict=True)
    drainage_class: str | None = Field(default=None, max_length=80)


class ExchangeableSodiumInput(BaseModel):
    """Paired measurements from the same caller-declared laboratory sample."""

    na_cmolc_kg: float = Field(ge=0, allow_inf_nan=False, strict=True)
    cec_cmolc_kg: float = Field(gt=0, allow_inf_nan=False, strict=True)
    method: str = Field(min_length=1, max_length=120, pattern=r"\S")

    @model_validator(mode="after")
    def validate_pair(self) -> ExchangeableSodiumInput:
        if self.na_cmolc_kg > self.cec_cmolc_kg:
            raise ValueError("exchangeable sodium cannot exceed CEC")
        return self


class ReclamationLabSample(BaseModel):
    """Caller-declared evidence for indicative HB60 evaluation, not local approval."""

    source_ref: str = Field(min_length=1, max_length=500, pattern=r"\S")
    observed_on: date
    ec_method: str = Field(min_length=1, max_length=80, pattern=r"\S")
    exchangeable_sodium: ExchangeableSodiumInput | None = None


class ReclamationAssessmentRequest(BaseModel):
    tenant_id: str
    field_id: str
    geometry_hash: str
    assessment_version: str = "reclamation-v1"
    land_quality_scenario: LandQualityScenario | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    salinity_probability: float = Field(ge=0, le=1)
    sodicity_probability: float = Field(ge=0, le=1)
    gypsum_probability: float = Field(ge=0, le=1)
    stoniness_fraction: float = Field(ge=0, le=1)
    compaction_risk: float = Field(ge=0, le=1)
    leveling_need: float = Field(ge=0, le=1)
    drainage_need: Literal["none", "monitor", "surface", "subsurface", "combined"]
    crop_suitability_score: float = Field(ge=0, le=1)
    ec_lab_ds_m: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    esp_pct: float | None = Field(default=None, ge=0, le=100)
    # Caller assertions, not evidence (F-SN-02): they gate, but never by themselves grant,
    # a rate or execution action; the builder also requires each action's policy properties.
    irrigation_water_profile_approved: bool = False
    drainage_engineering_verified: bool = False
    lab_verified: bool = False
    lab_sample: ReclamationLabSample | None = None
    gypsum_scenario: GypsumScenarioInput | None = None
    land_capability_scenario: LandCapabilityScenarioInput | None = None
    # Only a server-known reference profile; callers cannot supply adoption or thresholds.
    # The comparison is evidence only: it never grants or revokes an allowed action.
    standards_profile_id: Literal["YE-default"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_esp_source(self) -> ReclamationAssessmentRequest:
        if self.lab_sample and self.lab_sample.exchangeable_sodium and self.esp_pct is not None:
            raise ValueError("provide either direct ESP or exchangeable sodium and CEC, not both")
        return self


class ReclamationAssessmentProduct(BaseModel):
    product_id: str = Field(default_factory=lambda: f"rap_{uuid4().hex}")
    tenant_id: str
    field_id: str
    geometry_hash: str
    assessment_version: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    suitability_class: Literal[
        "suitable", "conditionally_suitable", "marginal", "not_currently_suitable"
    ]
    reclamation_priority: Literal["low", "medium", "high", "critical"]
    interventions: list[dict]
    phased_plan: list[dict]
    allowed_actions: list[str]
    blocked_actions: list[str]
    confidence: float = Field(ge=0, le=1)
    provenance: dict


class ReclamationEconomicsRequest(BaseModel):
    tenant_id: str
    field_id: str
    area_ha: float = Field(gt=0, allow_inf_nan=False)
    currency: str = "USD"
    water_cost_per_m3: float = Field(ge=0, allow_inf_nan=False)
    energy_cost_per_kwh: float = Field(ge=0, allow_inf_nan=False)
    gypsum_cost_per_tonne: float = Field(ge=0, allow_inf_nan=False)
    drainage_cost_per_ha: float = Field(ge=0, allow_inf_nan=False)
    leveling_cost_per_ha: float = Field(ge=0, allow_inf_nan=False)
    stone_removal_cost_per_ha: float = Field(ge=0, allow_inf_nan=False)
    expected_annual_margin_per_ha: float = Field(ge=0, allow_inf_nan=False)
    discount_rate: float = Field(default=0.1, ge=0, le=1)
    horizon_years: int = Field(default=10, ge=1, le=30)
    water_m3_per_ha: float = Field(default=0, ge=0, allow_inf_nan=False)
    energy_kwh_per_ha: float = Field(default=0, ge=0, allow_inf_nan=False)
    gypsum_t_per_ha: float = Field(default=0, ge=0, allow_inf_nan=False)
    drainage_required: bool = False
    leveling_required: bool = False
    stone_removal_required: bool = False
    expected_reclamation_assessment_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"\S",
        exclude_if=lambda value: value is None,
    )

    expected_drainage_assessment_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"\S",
        exclude_if=lambda value: value is None,
    )


class ReclamationScenario(BaseModel):
    name: Literal["minimum", "balanced", "full"]
    capex: float
    annual_opex: float
    expected_annual_benefit: float
    payback_years: float | None
    npv: float
    risk_adjusted_npv: float
    implementation_years: float
    assumptions: dict


class ReclamationEconomicsProduct(BaseModel):
    product_id: str = Field(default_factory=lambda: f"rep_{uuid4().hex}")
    tenant_id: str
    field_id: str
    currency: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    scenarios: list[ReclamationScenario]
    recommended_scenario: str | None
    provenance: dict


# P3 drainage_need -> the drainage_class vocabulary consumed by the canonical
# salinity state ({good, moderate, poor, unknown}).  Engineering-level needs
# map to "poor"; a "none"/"monitor" verdict reached without water-table
# evidence maps to "unknown" so downstream leaching gates stay closed.
_P3_TO_SALINITY_DRAINAGE = {
    "none": "good",
    "monitor": "moderate",
    "surface": "poor",
    "subsurface": "poor",
    "combined": "poor",
}


def p3_drainage_need_to_salinity_class(
    drainage_need: str | None, limitations: list[str] | tuple[str, ...] = ()
) -> Literal["good", "moderate", "poor", "unknown"]:
    """Map a P3 ``drainage_need`` onto the salinity drainage vocabulary."""
    mapped = _P3_TO_SALINITY_DRAINAGE.get(drainage_need or "")
    if mapped is None:
        return "unknown"
    if mapped in {"good", "moderate"} and "water_table_depth_unknown" in limitations:
        return "unknown"
    return mapped
