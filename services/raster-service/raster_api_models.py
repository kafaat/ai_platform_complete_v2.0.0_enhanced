"""Pydantic request/response models and API enums for raster-service.

Extracted from main.py during staged decomposition.  main.py re-exports these
symbols for backward compatibility with routers, workers, and existing tests.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    PrivateAttr,
    field_validator,
    model_validator,
)


class IndicatorKind(StrEnum):
    ndvi = "ndvi"
    evi = "evi"
    savi = "savi"
    ndwi = "ndwi"
    ndmi = "ndmi"
    gndvi = "gndvi"
    fapar = "fapar"
    vari = "vari"
    gli = "gli"
    tgi = "tgi"
    ndre = "ndre"
    reci = "reci"
    gci = "gci"
    arvi = "arvi"
    sipi = "sipi"
    nbr = "nbr"
    ccci = "ccci"
    msi = "msi"
    msavi = "msavi"
    moisture = "moisture"
    bsi = "bsi"
    bi = "bi"
    bi2 = "bi2"
    ndti = "ndti"
    dbsi = "dbsi"
    ndsi = "ndsi"
    satvi = "satvi"
    lst = "lst"
    cwsi = "cwsi"
    tvdi = "tvdi"
    tci = "tci"
    vhi = "vhi"
    et_inputs = "et_inputs"
    truecolor = "truecolor"


# S3-b: اسم مؤشّر كشف التغيّر على الحدود — مطابق لـchange_detection.canonical_index
# (التطابق مفروض باختبار). لا يُستورَد منها: هذه الوحدة ورقة (stdlib + pydantic)
# تحمّلها اختبارات بمسارها بلا مجلّد الخدمة على sys.path.
_CHANGE_INDEX_ALIASES = {
    "salt": "salinity",
    "soil_salinity": "salinity",
    "ndvu": "ndvi",
    "vegetation": "ndvi",
}
_CHANGE_INDEXES = {k.value for k in IndicatorKind} - {"truecolor", "et_inputs"} | {"salinity"}


def canonical_change_index(index: str | None) -> str:
    """يطبّع اسم المؤشّر ويرفع ValueError («unknown_change_index») للمجهول."""
    key = str(index or "").strip().lower().replace(" ", "_").replace("-", "_")
    key = _CHANGE_INDEX_ALIASES.get(key, key)
    if key not in _CHANGE_INDEXES:
        raise ValueError(f"unknown_change_index: {index!r}")
    return key


class SourceFormat(StrEnum):
    sentinel2_l2a = "sentinel2_l2a"
    sentinel2_l1c = "sentinel2_l1c"
    landsat8 = "landsat8"
    drone_orthomosaic = "drone_orthomosaic"
    custom = "custom"


class JobStatus(StrEnum):
    pending = "pending"
    processing = "processing"
    completed = "completed"
    processed_unpublished = "processed_unpublished"
    failed = "failed"
    cancelled = "cancelled"


class BandMapping(BaseModel):
    red: int | None = None
    green: int | None = None
    blue: int | None = None
    nir: int | None = None
    rededge: int | None = None
    swir1: int | None = None
    swir2: int | None = None
    scl: int | None = None
    clp: int | None = None
    clp_encoding: Literal["unit_interval", "percent", "uint8_255"] | None = Field(
        default=None,
        # Preserve existing SCL-only processing/provenance identities.
        exclude_if=lambda value: value is None,
        description="Required with clp: probability stored in 0..1, 0..100, or 0..255 units.",
    )
    clm: int | None = None
    qa_pixel: int | None = None

    @model_validator(mode="after")
    def _clp_requires_encoding(self) -> BandMapping:
        if self.clp is not None and self.clp_encoding is None:
            raise ValueError(
                "clp_encoding is required when clp is provided; "
                "choose unit_interval, percent, or uint8_255"
            )
        return self


# A scale of zero turns every band into its offset; below zero, or not a number, it is no scale.
ReflectanceScale = Annotated[FiniteFloat, Field(gt=0)]


class ProcessRequest(BaseModel):
    # Internal request-bound provider receipt; never accepted from API JSON.
    _verified_stac_capture: dict[str, str] | None = PrivateAttr(default=None)
    _spatial_sampling: dict | None = PrivateAttr(default=None)
    _landsat_st: dict | None = PrivateAttr(default=None)
    _cdse_native_product: object = PrivateAttr(default=None)
    # Per-asset checksum records (raster_stage_receipt.asset_integrity); a
    # mismatch makes the processing runner refuse the request.
    _asset_integrity: list[dict] | None = PrivateAttr(default=None)
    tenant_id: str
    field_id: str | None = None
    raster_url: str | None = None
    indicator: IndicatorKind
    source_format: SourceFormat
    bands: BandMapping
    clip_polygon_geojson: dict | None = None
    apply_cloud_mask: bool = True
    reflectance_scale: ReflectanceScale | None = None
    reflectance_offset: FiniteFloat | None = None
    # What the stored pixel values are. A request reflectance_scale/offset on a floating-point
    # raster is applied only when the caller declares the floats are raw DN ("raw_dn");
    # otherwise an already-decoded reflectance raster would be decoded twice. Floats declared
    # "reflectance" whose own GDAL tags carry a transform are refused: one of the two is wrong,
    # and reflectance_scale=1 with reflectance_offset=0 says that it is the tags.
    pixel_values: Literal["raw_dn", "reflectance"] | None = None
    tiling_strategy: str = "pyramid"
    zoom_min: int = 10
    zoom_max: int = 18
    scene_id: str | None = None
    capture_datetime: str | None = None
    precomputed_index: bool = False
    provider: str | None = None
    geometry_revision: int | None = None
    raw_qa_required: bool = True
    min_raw_quality_score: float = Field(default=0.0, ge=0.0, le=1.0)
    sun_azimuth_deg: float | None = Field(default=None, ge=0.0, le=360.0)
    sun_altitude_deg: float | None = Field(default=None, ge=-90.0, le=90.0)


class RawDataProcessRequest(BaseModel):
    tenant_id: str
    field_id: str | None = None
    raster_url: str
    bands: list[int] | None = Field(default=None, description="1-based raw band indices to inspect")
    normalize_reflectance: bool = False
    include_tags: bool = False
    max_pixels: int = Field(default=2_000_000, ge=10_000, le=25_000_000)
    source_kind: str = "satellite_raster"
    product_level: str = "raw_or_provider_processed_raster"
    capture_datetime: str | None = None


class RawDataProcessResponse(BaseModel):
    schema: str
    status: str
    tenant_id: str
    field_id: str | None = None
    source: dict
    raw_bands: list[dict]
    normalized_bands: list[dict] = Field(default_factory=list)
    tags: dict = Field(default_factory=dict)
    source_kind: str = "satellite_raster"
    product_level: str = "raw_or_provider_processed_raster"
    quality_flags: dict = Field(default_factory=dict)
    quality_score: dict = Field(default_factory=dict)
    spatial_alignment: dict = Field(default_factory=dict)
    temporal_alignment: dict = Field(default_factory=dict)
    provenance: dict


class BatchProcessRequest(BaseModel):
    tenant_id: str
    field_id: str | None = None
    raster_url: str | None = None
    indicators: list[IndicatorKind]
    source_format: SourceFormat
    bands: BandMapping
    clip_polygon_geojson: dict | None = None
    apply_cloud_mask: bool = True
    # As in ProcessRequest: every field here reaches the single requests and the claim key.
    reflectance_scale: ReflectanceScale | None = None
    reflectance_offset: FiniteFloat | None = None
    pixel_values: Literal["raw_dn", "reflectance"] | None = None
    scene_id: str | None = None
    capture_datetime: str | None = None
    geometry_revision: int | None = None
    raw_qa_required: bool = True
    min_raw_quality_score: float = Field(default=0.0, ge=0.0, le=1.0)
    sun_azimuth_deg: float | None = Field(default=None, ge=0.0, le=360.0)
    sun_altitude_deg: float | None = Field(default=None, ge=-90.0, le=90.0)


class SearchRequest(BaseModel):
    bbox: list[float] = Field(..., min_length=4, max_length=4)
    datetime_start: str
    datetime_end: str
    max_cloud_pct: float = 30
    limit: int = 20


class HistoricalBackfillPreset(StrEnum):
    last_2_years = "last_2_years"
    auto_12_months = "auto_12_months"
    extended_3_years = "extended_3_years"
    research_5_years = "research_5_years"
    custom = "custom"


BACKFILL_PRESET_MONTHS = {
    HistoricalBackfillPreset.last_2_years: 24,
    HistoricalBackfillPreset.auto_12_months: 12,
    HistoricalBackfillPreset.extended_3_years: 36,
    HistoricalBackfillPreset.research_5_years: 60,
}


class HistoricalBackfillRequest(BaseModel):
    bootstrap_key: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    tenant_id: str | None = None
    preset: HistoricalBackfillPreset = HistoricalBackfillPreset.last_2_years
    from_date: str | None = None
    to_date: str | None = None
    months: int | None = Field(default=None, ge=1, le=120)
    indices: list[IndicatorKind] = Field(
        default_factory=lambda: [
            IndicatorKind.ndvi,
            IndicatorKind.ndmi,
            IndicatorKind.savi,
            IndicatorKind.evi,
        ]
    )
    max_cloud_pct: float = Field(default=50, ge=0, le=100)
    limit_per_month: int = Field(default=8, ge=1, le=8)
    geometry_revision: int | None = None
    apply_cloud_mask: bool = True
    source: str = Field(default="sentinel-2")
    clip_polygon_geojson: dict | None = None
    dry_run: bool = False


class ProcessDateRequest(BaseModel):
    """طلب معالجة مشهد مفرد لتاريخٍ اختاره المستخدم (V8-05 PR1-a).

    يفصل «اختيار التاريخ» عن «المعالجة»: المستخدم يختار تاريخاً من الشريط الزمنيّ (يحمل
    scene_id من الكتالوج)، فتُنشأ تشغيلة single_scene واحدة يعالجها العامل لاتزامنيّاً.
    مجرّد اختيار التاريخ لا يستدعي هذه النقطة — التصيير من COG جاهز بلا معالجة."""

    tenant_id: str | None = None
    date: str = Field(..., description="تاريخ الالتقاط المستهدَف YYYY-MM-DD")
    index: IndicatorKind
    scene_id: str = Field(..., description="مُعرّف المشهد من كتالوج STAC (من خيار التاريخ)")
    geometry_revision: int | None = None
    max_cloud_pct: float = Field(default=60, ge=0, le=100)
    apply_cloud_mask: bool = True
    clip_polygon_geojson: dict | None = None


class AutoBackfillPolicy(BaseModel):
    enabled: bool = True
    default_preset: HistoricalBackfillPreset = HistoricalBackfillPreset.last_2_years
    extended_preset: HistoricalBackfillPreset = HistoricalBackfillPreset.extended_3_years
    research_preset: HistoricalBackfillPreset = HistoricalBackfillPreset.research_5_years
    default_indices: list[str] = [
        "truecolor",
        "ndvi",
        "ndmi",
        "ndre",
        "msi",
        "msavi",
        "ndwi",
        "ndsi",
    ]
    max_cloud_pct: float = 50
    note: str = (
        "Use last_2_years on field creation (two-season agronomic baseline). Core "
        "timeline imagery follows agronomic policy: Sentinel-2 scenes every 3-5 days "
        "when clear scene percentage is >=50% (cloud <=50%), with >=70% clear marked "
        "high quality. Advanced indicators remain opt-in/on-demand."
    )


class SceneCandidate(BaseModel):
    item_id: str | None = None
    datetime: str | None = None
    cloud_cover_pct: float | None = None
    # ``False`` صراحةً ⇒ ``cloud_cover_pct`` غير مقيس ولو حمل قيمة (RS-01).
    cloud_cover_known: bool | None = None
    aoi_cloud_pct: float | None = None
    coverage_pct: float | None = None
    view_angle: float | None = None
    provider_quality: float | None = None
    source: str | None = None
    properties: dict | None = None


class SceneRankRequest(BaseModel):
    scenes: list[SceneCandidate]
    mode: str = Field(default="best_available")
    max_cloud_pct: float = Field(default=40, ge=0, le=100)
    prefer_recent_days: int = Field(default=45, ge=1, le=3650)


class MosaicPlanRequest(BaseModel):
    bbox: list[float] = Field(..., min_length=4, max_length=4)
    datetime_start: str
    datetime_end: str
    max_cloud_pct: float = Field(default=40, ge=0, le=100)
    limit: int = Field(default=20, ge=1, le=100)
    mosaic_rule: str = Field(default="least_cloud_then_recent")


class GeoParquetExportRequest(BaseModel):
    tenant_id: str | None = None
    field_ids: list[str] | None = None
    include_raster_assets: bool = True
    output_name: str = Field(default="field_analytics")


class _TimeSeriesScene(BaseModel):
    """Leaf validation contract; do not import the runtime analysis module here."""

    datetime: str | None = None
    date: str | None = None
    mean: FiniteFloat | None = None

    @field_validator("mean", mode="before")
    @classmethod
    def reject_boolean_value(cls, value):
        if isinstance(value, bool):
            raise ValueError("scene value must be a finite number, not a boolean")
        return value

    @field_validator("datetime", "date")
    @classmethod
    def validate_calendar_date(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[Tt ].+)?", value):
            raise ValueError("scene date must be an ISO calendar date or timestamp")
        try:
            datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("scene date must be an ISO calendar date or timestamp") from None
        return value


def _validated_scene(scene: dict) -> dict:
    # Validate per list item so a 422 ``loc`` names the scene index
    # (["body", "scene_values", 3, "mean"]); the nested ValidationError keeps its
    # field location. The original dictionary is returned unchanged to preserve
    # provenance/extra keys and the existing dictionary-based API.
    _TimeSeriesScene.model_validate(scene)
    return scene


class TimeSeriesAnalyzeRequest(BaseModel):
    scene_values: list[Annotated[dict, AfterValidator(_validated_scene)]]
    #: What the values are of. Without it the answer says rising or falling, not better or worse.
    index: str | None = Field(None, max_length=40)


class ManagementZonesRequest(BaseModel):
    pixel_values: list[float]
    n_zones: int = 3
    base_rate: float | None = None
    strategy: str = "compensate"


MAX_CHANGE_GRID_CELLS = 256 * 256


class ChangeGridIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    crs: str = Field(min_length=1, max_length=128)
    transform: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat]
    geometry_revision: int = Field(ge=0)
    rows: int = Field(ge=1, le=256)
    cols: int = Field(ge=1, le=256)
    #: Said of a drone's grid alone: its figures are not a satellite's for the same crop (ADR-0061).
    camera: Literal["drone"] | None = None


class ChangeComparisonEvidence(BaseModel):
    """Pair-specific measurements declared by the authenticated raster caller.

    This is metadata for screening, never proof of a cause or a field intervention.
    Registration is measured on the input grid, in pixels.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    evidence_id: str = Field(min_length=1, max_length=128)
    registration_rmse_px: FiniteFloat = Field(ge=0)
    sensor_before: str = Field(min_length=1, max_length=80)
    sensor_after: str = Field(min_length=1, max_length=80)
    baseline_before: str = Field(min_length=1, max_length=80)
    baseline_after: str = Field(min_length=1, max_length=80)
    processing_level_before: str = Field(min_length=1, max_length=80)
    processing_level_after: str = Field(min_length=1, max_length=80)
    phenology_comparable: bool


class ChangeDetectRequest(BaseModel):
    comparison_evidence: ChangeComparisonEvidence | None = None
    field_id: str
    index: str = "ndvi"
    date_before: str
    date_after: str
    grid_before: list[list[float | None]]
    grid_after: list[list[float | None]]
    grid_before_identity: ChangeGridIdentity | None = None
    grid_after_identity: ChangeGridIdentity | None = None

    # S3-b: اسم مُطبَّع من القائمة المعروفة (SALINITY ≡ salinity)؛ المجهول ⇒ 422.
    @field_validator("index")
    @classmethod
    def known_index(cls, value: str) -> str:
        return canonical_change_index(value)

    @model_validator(mode="after")
    def aligned_spatial_support(self):
        if self.comparison_evidence is not None:
            start = datetime.strptime(self.date_before, "%Y-%m-%d").date()
            end = datetime.strptime(self.date_after, "%Y-%m-%d").date()
            if start >= end or (start.isoformat(), end.isoformat()) != (
                self.date_before,
                self.date_after,
            ):
                raise ValueError("change_comparison_requires_ordered_iso_dates")
        before, after = self.grid_before_identity, self.grid_after_identity
        if before is None and after is None:
            return self
        if before is None or after is None:
            raise ValueError("change_grid_identity_pair_required")
        if error := change_grid_alignment_error(before, after, self.grid_before, self.grid_after):
            raise ValueError(error)
        return self

    slight_threshold: float = 0.1
    severe_threshold: float = 0.2


def change_grid_alignment_error(
    before: ChangeGridIdentity,
    after: ChangeGridIdentity,
    grid_before: list[list[float | None]],
    grid_after: list[list[float | None]],
) -> str | None:
    """عقد المحاذاة المشترك لطرح شبكتين — يُرجِع رمز الرفض أو None عند التطابق.

    مصدر واحد لـ``/v1/change/detect`` و``/v1/fields/{field_id}/change``: الهويّة كاملةً
    (CRS + affine + geometry_revision + rows/cols) متطابقة حرفيّاً، affine غير منفرد،
    والأبعاد الفعليّة تطابق المُعلَنة. لا إعادة إسقاط/اعتيان صامتة — يُرفض عدم التطابق.
    """
    if before.camera != after.camera:
        return "change_grid_different_cameras"
    if before != after:
        return "change_grid_spatial_identity_mismatch"
    a, b, _, d, e, _ = before.transform
    if a * e - b * d == 0:
        return "change_grid_singular_transform"
    for grid in (grid_before, grid_after):
        if len(grid) != before.rows or any(len(row) != before.cols for row in grid):
            return "change_grid_dimensions_mismatch"
    return None


class FvcComputeRequest(BaseModel):
    field_id: str
    date: str
    ndvi_grid: list[list[float | None]]
    method: str = "cumulative_frequency"
    ndvi_soil: float | None = None
    ndvi_veg: float | None = None


class SarAcquisition(BaseModel):
    """مشهد Sentinel-1 GRD واحد: مصدرا VV/VH بقدرة خطّيّة مُعايَرة + هندسة المدار."""

    item_id: str = Field(min_length=1, max_length=200)
    datetime: str = Field(min_length=10, max_length=40)
    relative_orbit: int | None = Field(default=None, ge=1, le=175)
    orbit_state: Literal["ascending", "descending"] | None = None
    vv_url: str = Field(min_length=1, max_length=2048)
    vh_url: str = Field(min_length=1, max_length=2048)


class MoistureEvent(BaseModel):
    date: str = Field(min_length=10, max_length=40)
    kind: Literal["rain", "irrigation"]
    amount_mm: FiniteFloat | None = Field(default=None, ge=0)


class SarTillageChangeInput(BaseModel):
    """مُدخلات دليل التغيّر الراداريّ حول تاريخ حراثة (``SarRviRequest.date``)."""

    field_geometry: dict  # GeoJSON Polygon/MultiPolygon بـEPSG:4326
    acquisitions: list[SarAcquisition] = Field(default_factory=list, max_length=40)
    backscatter_kind: Literal["sigma0_linear", "gamma0_linear"]
    moisture_events: list[MoistureEvent] = Field(default_factory=list, max_length=200)
    moisture_checked: bool = False
    surface_state_before: Literal["bare", "vegetated", "unknown"] = "unknown"
    window_days: int = Field(default=24, ge=1, le=36)

    @field_validator("field_geometry")
    @classmethod
    def _polygon_only(cls, v: dict) -> dict:
        if not isinstance(v, dict) or v.get("type") not in ("Polygon", "MultiPolygon"):
            raise ValueError("field_geometry يجب أن يكون GeoJSON Polygon أو MultiPolygon")
        return v


class SarRviRequest(BaseModel):
    field_id: str
    date: str
    # mode="rvi" (الافتراضيّ، السلوك القائم): vv_grid/vh_grid إلزاميّتان.
    # mode="tillage_change_evidence": date = تاريخ الحراثة المُسجَّل، والمُدخلات في tillage.
    mode: Literal["rvi", "tillage_change_evidence"] = "rvi"
    vv_grid: list[list[float | None]] | None = None
    vh_grid: list[list[float | None]] | None = None
    in_db: bool = False
    tillage: SarTillageChangeInput | None = None

    @model_validator(mode="after")
    def _mode_inputs(self) -> SarRviRequest:
        if self.mode == "rvi" and (self.vv_grid is None or self.vh_grid is None):
            raise ValueError("mode=rvi يتطلّب vv_grid وvh_grid")
        if self.mode == "tillage_change_evidence" and self.tillage is None:
            raise ValueError("mode=tillage_change_evidence يتطلّب tillage")
        return self


class TerrainRequest(BaseModel):
    dem_url: str
    # Read from the file; a value sent here is only compared with it.
    pixel_size_m: float | None = None


class ProcessFromStacRequest(BaseModel):
    tenant_id: str | None = None
    indicator: IndicatorKind = IndicatorKind.ndvi
    band_hrefs: dict[str, str]
    scene_id: str | None = None
    capture_datetime: str | None = None
    apply_cloud_mask: bool = True
    clip_polygon_geojson: dict | None = None
    source_format: SourceFormat = SourceFormat.sentinel2_l2a
    geometry_revision: int | None = None


class ProcessCdseRequest(BaseModel):
    admission_key: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$")
    tenant_id: str | None = None
    indicators: list[str] = ["ndvi"]
    bbox: list[float]
    geometry: dict | None = None
    lookback_days: int = 30
    max_cloud_pct: float = 40.0
    date_from: str | None = None
    date_to: str | None = None
    geometry_revision: int | None = None


class PrescriptionRequest(BaseModel):
    index: str = "ndvi"
    date: str = "latest"
    grid: int = Field(32, ge=2, le=256)
    n_zones: int = Field(3, ge=2, le=6)
    base_rate: float | None = None
    strategy: str = "compensate"


class FieldChangeRequest(BaseModel):
    index: str = "ndvi"
    date_a: str
    date_b: str
    grid: int = Field(32, ge=2, le=256)
    slight_threshold: float = 0.1
    severe_threshold: float = 0.2

    @field_validator("index")
    @classmethod
    def known_index(cls, value: str) -> str:
        return canonical_change_index(value)


class SalinityClassifyRequest(BaseModel):
    ndsi: float


class SalinityFitRequest(BaseModel):
    samples: list[dict]
