"""Request schemas shared by the cloud GIS routes."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Phase6BoundaryExtractRequest(BaseModel):
    field_id: str
    seed_geometry: dict[str, Any] | None = None
    imagery_id: str | None = None
    imagery_bbox: list[float] | None = None
    model: str = "sam2-geosam"
    simplify_tolerance_m: float = Field(default=2.0, ge=0, le=50)
    human_review_required: bool = True


class PrescriptionGenerateRequest(BaseModel):
    zone_features: list[dict[str, Any]]
    crop: str
    prescription_type: str
    target_yield_t_ha: float | None = Field(default=None, ge=0)


class YieldStabilityRequest(BaseModel):
    history: dict[str, list[float]] | list[dict[str, Any]]


class ProfitabilityMapRequest(BaseModel):
    zones: list[dict[str, Any]]
    market_price_per_t: float = Field(gt=0)
    variable_costs_per_ha: dict[str, float] = Field(default_factory=dict)


class DigitalTwinSnapshotRequest(BaseModel):
    farm: dict[str, Any]
    fields: list[dict[str, Any]] = Field(default_factory=list)
    weather: dict[str, Any] = Field(default_factory=dict)
    soil: dict[str, Any] = Field(default_factory=dict)
    irrigation: dict[str, Any] = Field(default_factory=dict)
    equipment: list[dict[str, Any]] = Field(default_factory=list)
    economics: dict[str, Any] = Field(default_factory=dict)
    ai: dict[str, Any] = Field(default_factory=dict)


class CogRegistryRequest(BaseModel):
    field_id: str | None = None
    scene_id: str | None = None
    product_date: str
    index_type: str = Field(min_length=1)
    cog_url: str = Field(min_length=1)
    # غياب القيمة = مجهول، لا 0% (G11). / Absent = unknown cover, not a clear sky.
    cloud_pct: float | None = Field(default=None, ge=0, le=100)
    shadow_pct: float = 0
    nodata_pct: float = 0
    haze_pct: float = 0
    resolution_m: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    bbox: list[float] | dict[str, Any] | None = None
    bands: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class EditingSessionRequest(BaseModel):
    field_id: str
    viewport: dict[str, Any] = Field(default_factory=dict)
    enabled_layers: list[str] = Field(default_factory=list)
    active_tool: str | None = None
    undo_stack: list[dict[str, Any]] = Field(default_factory=list)
    redo_stack: list[dict[str, Any]] = Field(default_factory=list)


class LockRequest(BaseModel):
    field_id: str
    ttl_seconds: int = Field(default=900, ge=60, le=7200)
    reason: str | None = None


class StacSearchRequest(BaseModel):
    field_id: str | None = None
    index_type: str | None = None
    min_quality: int | None = Field(default=None, ge=0, le=100)
    max_cloud: float | None = Field(default=None, ge=0, le=100)
    bbox: list[float] | None = None
    limit: int = Field(default=100, ge=1, le=1000)


class UndoRedoRequest(BaseModel):
    field_id: str
    action: str = Field(pattern="^(push|undo|redo)$")
    event: dict[str, Any] | None = None


class BoundaryPlanRequest(BaseModel):
    field_id: str
    input_type: str = "sentinel2"
    bbox: list[float] | None = None
    model: str = "sam2-geosam"


class ManagementZoneRequest(BaseModel):
    values: list[float]
    n_zones: int = Field(default=3, ge=2, le=7)
