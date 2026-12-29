"""api/field_models.py — نماذج ومساعدات نطاق الحقول (Fields) — تفكيك B1.

العنقود الأكبر المُستخرَج من الوحدة الضخمة ``api/main.py`` (نمط B1: تقليص
god-module): نماذج Pydantic للحقل (ملخّص/تفاصيل/إنشاء/استيراد/تحديث/توصية) +
مُطبِّعات الصفوف (DB→نموذج) + بنّاء التحديث الجزئيّ + أعمدة SELECT + مُرشِّح
التداخل المعتبَر. كلّها **منطق نماذج صرف** (pydantic + stdlib فقط) بلا I/O وبلا
أيّ تبعيّة على ``api.main`` — فتُستورَد من ``routers/fields`` و``routers/recommendations``
والاختبارات مباشرةً.

تبقى في ``api.main`` المساعِدات العامّة غير الخاصّة بالحقل (``_clamp_list_window``،
``_build_versioned_update`` المشترك مع المواسم) ومساعِدات الترميز الجغرافيّ
(``_centroid_from_bbox``/``_reverse_geocode`` — يستخدمها أيضاً ``routers/geo``)،
ومعالِج الحفظ ``_persist_field`` (I/O على القاعدة) انتقل إلى ``routers/fields``.
"""

from __future__ import annotations

import json as _json
import logging
import math
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, ClassVar, Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator

from api.api_models import ActivityCreateRequest, ActivitySummary, KeepsUndeclaredKeys


class FieldSummary(BaseModel):
    """ملخّص حقل للقائمة (HomeScreen)."""

    field_id: str
    farm_id: str
    name_ar: str
    crop: str
    area_ha: float
    quality_grade: str  # READY/LIMITED/PENDING_LAB/BLOCKED
    last_observation_at: str | None = None
    pending_activities: int = 0
    health_summary_ar: str  # "صحّي" / "يحتاج ريّ" / "إجهاد ملحي"
    soil_type: str | None = None  # نوع التربة (يُمرَّر للواجهة بدل ضياعه)
    manager: str | None = None  # المسؤول عن الحقل
    # حقول مُثراة (v33): كود الحقل + مصدر الماء + الملكيّة + الكشف الآلي للموقع.
    field_code: str | None = None  # كود الحقل (مرجع المزارع)
    description: str | None = None  # وصف حرّ
    water_source: str | None = None  # well/canal/river/rainfed/tank/mixed
    ownership_type: str | None = None  # نوع الملكيّة
    country: str | None = None  # الدولة (مكتشفة آليّاً من المركز)
    region: str | None = None  # الإقليم/المحافظة (مكتشفة آليّاً من المركز)
    # حقول الخريطة (اختياريّة، توافق خلفيّ): مركز الحقل وهندسته لرسم المضلّع.
    lat: float | None = None
    lon: float | None = None
    geometry: dict | None = None


class FieldListTotals(BaseModel):
    """Whole-tenant totals. They never describe one page (PERF-03)."""

    field_count: int
    area_ha: float
    crop_count: int
    ready_count: int


class FieldListPage(BaseModel):
    """One bounded page of the field list, ordered by ``(name, field_id)``.

    ``total`` counts the rows matching the search; ``totals`` cover every field of the tenant.
    ``next_cursor`` is the next offset as text, or None on the last page.
    """

    items: list[FieldSummary]
    total: int
    limit: int
    next_cursor: str | None = None
    totals: FieldListTotals


# ─── تفاصيل الحقل المتقدّمة (v37) — ملء تدريجيّ بعد الإنشاء ────────
# القائمة (list_fields) تبقى رشيقة؛ هذه الأعمدة تُقرأ عبر GET /fields/{id}
# وتُحدَّث جزئيّاً عبر PATCH /fields/{id}. مصدر واحد لأسماء الأعمدة (يُعاد
# استخدامه في SELECT التفصيليّ وفي بنّاء التحديث الجزئيّ + الاختبارات).
# أعمدة أساسيّة قابلة للتعديل عبر PATCH (اسم الحقل ومحصوله). منفصلة عن المتقدّمة
# لأنّ الأخيرة تُعاد استخدامها في _FIELD_DETAIL_SELECT الذي يسرد name/crop سلفاً —
# فإضافتهما هناك تُكرّر العمود. تُستعمل هذه فقط في بناء جملة UPDATE.
_FIELD_BASIC_COLUMNS: tuple[str, ...] = (
    "name",
    "crop",
)

_FIELD_ADVANCED_COLUMNS: tuple[str, ...] = (
    "soil_ph",
    "soil_ec",
    "soil_om",
    "soil_n",
    "soil_p",
    "soil_k",
    "elevation_m",
    "slope_pct",
    "aspect",
    "climate_zone",
    "zone_key",  # v49: مفتاح الإقليم القانوني (agro_climate_zones) — يُفعّل تحليل السوق الإقليمي
    "annual_rainfall_mm",
    "owner_name",
    "lease_years",
    "registry_no",
    # نموذج الريّ/المياه التفصيليّ (v41) — ملء تدريجيّ عبر PATCH (Progressive Profiling)
    "irrigation_type",
    "irrigation_efficiency_pct",
    "flow_rate_m3h",
    "pump_type",
    "well_depth_m",
    "water_ec",
    # ربط المدير بمستخدم حقيقيّ (v41) — إضافيّ بجانب manager النصّيّ
    "manager_user_id",
)

# حدّ التداخل المعتبَر (م²) — أكبر منه ⇒ تداخل حقيقيّ لا مجرّد ملامسة حدود/انزياح GPS.
_MIN_FIELD_OVERLAP_M2 = 25.0


def _significant_overlaps(overlaps, min_m2: float = _MIN_FIELD_OVERLAP_M2) -> list:
    """يُرشّح صفوف التداخل بحيث يبقى ما تجاوزت مساحة تقاطعه الحدّ — دالّة نقيّة (لا DB).

    يقبل صفوف asyncpg.Record أو dict (كلاهما يدعم o["overlap_m2"]). قيمة None تُعامَل
    كصفر. يُستخدَم لتحويل قرار «تداخل معتبَر» إلى منطق قابل للاختبار offline.
    """
    return [o for o in overlaps if (o["overlap_m2"] or 0.0) > min_m2]


class FieldIntegrations(BaseModel):
    tenant_id: str
    field_id: str
    farm_id: str
    season_id: str | None
    device_id: str | None
    links: dict[str, bool]
    can_confirm_manual: bool = False
    memory: dict | None


class FieldDetail(FieldSummary):
    """تفاصيل حقل كاملة (لوحة التفاصيل) — يرث الملخّص ويضيف الأعمدة المتقدّمة.

    كلّها اختياريّة (ملء تدريجيّ): كيمياء التربة + المناخ الدقيق + الملكيّة.
    """

    # كيمياء التربة (نتائج مختبر)
    soil_ph: float | None = None
    soil_ec: float | None = None
    soil_om: float | None = None  # المادّة العضويّة %
    soil_n: float | None = None
    soil_p: float | None = None
    soil_k: float | None = None
    # المناخ الدقيق / التضاريس
    elevation_m: float | None = None
    slope_pct: float | None = None
    aspect: str | None = None
    climate_zone: str | None = None
    zone_key: str | None = None
    annual_rainfall_mm: float | None = None
    # تفاصيل الملكيّة
    owner_name: str | None = None
    lease_years: int | None = None
    registry_no: str | None = None
    # الريّ/المياه التفصيليّ (v41)
    irrigation_type: str | None = None  # drip/pivot/flood/sprinkler/rainfed/subsurface
    irrigation_efficiency_pct: float | None = None
    flow_rate_m3h: float | None = None  # تدفّق المضخّة م³/ساعة
    pump_type: str | None = None
    well_depth_m: float | None = None
    water_ec: float | None = None  # ملوحة الماء dS/m
    manager_user_id: int | None = None  # FK إلى users(id) (v47)
    row_version: int | None = None  # عمّاد التزامن التفاؤليّ (v61) — يتزايد كلّ تحديث
    # إصدار الحدّ الجزئيّ (v134) — يتزايد فقط حين تتغيّر الهندسة (لا مع أيّ تعديل مثل
    # row_version). يمكّن العميل من كشف تراكب الخريطة/الراستر القديم دون ضمّ سجلّ التاريخ.
    geometry_version: int | None = None


class FieldUpdateRequest(BaseModel):
    """طلب تحديث جزئيّ لتفاصيل حقل — كلّ الحقول اختياريّة (ملء تدريجيّ).

    تُحدَّث الأعمدة المُرسَلة فقط (الموجودة في الـpayload) — لا تُمسح غير المُرسَلة.
    التمييز بين «لم يُرسَل» و«أُرسِل null» عبر model_fields_set (انظر _build_field_update).
    """

    # بصمة Idempotency-Key تُميّز «لم يُرسَل» عن «أُرسِل null» (api.idempotency.model_digest).
    IDEMPOTENCY_DIGEST_PRESENCE: ClassVar[bool] = True

    # أساسيّة قابلة للتعديل (اسم/محصول الحقل) — تُمكّن زرّ «تعديل الحقل» من الحفظ.
    name: str | None = Field(default=None, min_length=1, max_length=100)
    crop: str | None = Field(default=None, max_length=50)
    soil_ph: float | None = Field(default=None, ge=0, le=14)
    soil_ec: float | None = Field(default=None, ge=0)
    soil_om: float | None = Field(default=None, ge=0)  # المادّة العضويّة %
    soil_n: float | None = Field(default=None, ge=0)
    soil_p: float | None = Field(default=None, ge=0)
    soil_k: float | None = Field(default=None, ge=0)
    elevation_m: float | None = None
    slope_pct: float | None = Field(default=None, ge=0)
    aspect: str | None = Field(default=None, max_length=20)
    climate_zone: str | None = Field(default=None, max_length=40)
    zone_key: str | None = Field(default=None, max_length=64)
    annual_rainfall_mm: float | None = Field(default=None, ge=0)
    owner_name: str | None = Field(default=None, max_length=100)
    lease_years: int | None = Field(default=None, ge=0)
    registry_no: str | None = Field(default=None, max_length=50)
    # الريّ/المياه التفصيليّ (v41)
    irrigation_type: str | None = Field(default=None, max_length=20)
    irrigation_efficiency_pct: float | None = Field(default=None, ge=0, le=100)
    flow_rate_m3h: float | None = Field(default=None, ge=0)
    pump_type: str | None = Field(default=None, max_length=30)
    well_depth_m: float | None = Field(default=None, ge=0)
    water_ec: float | None = Field(default=None, ge=0)
    manager_user_id: int | None = Field(default=None, ge=1)  # FK users(id) (v47)
    geometry: dict | None = None  # update field boundary after Geometry Guard validation
    pivot: dict | None = None  # center/radius/angles for canonical pivot boundary edits
    # تزامن تفاؤليّ (v61، اختياريّ/متوافق رجعيّاً): إصدار الحقل الأساس وقت قراءة
    # العميل. إن مُرِّر ولم يطابق row_version الحاليّ ⇒ 409 تعارض (كشف تعديل متباعد
    # offline). ليس عموداً يُكتَب — مستثنى من _build_field_update (ليس في الأعمدة).
    base_version: int | None = Field(default=None, ge=1)
    # دمج آليّ 3-way (اختياريّ): قيم الأعمدة كما قرأها العميل وقت base_version. عند
    # تعارض الإصدار، إن كان الخادم لم يمسّ عموداً (server == base) فتغيير العميل عليه
    # آمن ⇒ يُدمَج آليّاً؛ التعارض الحقيقيّ فقط حين غيّر الطرفان العمود نفسه. ليس
    # عموداً يُكتَب — مستثنى من _build_field_update (ليس في الأعمدة).
    base_values: dict | None = Field(default=None)


def _build_field_update(req: FieldUpdateRequest) -> tuple[str, list]:
    """يبني جملة SET للتحديث الجزئيّ من الحقول المُرسَلة فقط — دالّة نقيّة (لا DB).

    يُرجِع (set_clause, values) حيث set_clause = "col1 = $1, col2 = $2 …" والقيم
    بالترتيب نفسه. تُستخدَم القيم لاحقاً بعد إلحاق معرّف الحقل ($N) في WHERE.
    يُميّز «لم يُرسَل» (يُتجاهَل) عن «أُرسِل null» (يُمسح العمود) عبر model_fields_set.

    يرفع ValueError لو لم تُرسَل أيّ حقول — لا UPDATE فارغ (يعالجه الـendpoint 422).
    """
    sent = req.model_fields_set
    data = req.model_dump()
    assignments: list[str] = []
    values: list = []
    idx = 1
    for col in ("geometry", *_FIELD_BASIC_COLUMNS, *_FIELD_ADVANCED_COLUMNS):
        if col in sent:
            if col == "geometry":
                assignments.append(f"{col} = ${idx}::jsonb")
                values.append(_json.dumps(data[col]) if data[col] is not None else None)
            else:
                assignments.append(f"{col} = ${idx}")
                values.append(data[col])
            idx += 1
    if not assignments:
        raise ValueError("no fields to update")
    return ", ".join(assignments), values


class FieldRecommendationRequest(BaseModel):
    field_id: str
    farm_id: str = ""
    crop: str
    current_indicators: dict = Field(default_factory=dict)
    growth_stage: str | None = None
    district_id: str | None = None


def field_quality_grade(state: dict | str | None) -> str:
    """Project the canonical decision state; missing evidence never means READY.

    The grade describes the stored projection, not a new agronomic assessment.
    Both JSONB strings (asyncpg) and a freshly recomputed dictionary use this contract.
    """
    if isinstance(state, str):
        try:
            state = _json.loads(state)
        except (ValueError, TypeError):
            return "LIMITED"
    if not isinstance(state, dict):
        return "LIMITED"
    validity = state.get("validity")
    mode = state.get("execution_mode")
    if validity == "valid" and mode == "auto":
        return "READY"
    if validity in {"conflicted", "invalid"}:
        return "BLOCKED"
    inputs = state.get("inputs") if isinstance(state.get("inputs"), dict) else {}
    soil_age = state.get("soil_age_days", inputs.get("soil_age_days"))
    if validity == "insufficient" and soil_age is None:
        return "PENDING_LAB"
    if mode == "blocked":
        return "BLOCKED"
    return "LIMITED"


# A scalar, tenant-bound projection keeps field list/detail queries unambiguous.
_FIELD_QUALITY_SELECT = (
    "(SELECT jsonb_build_object('validity', fs.validity, "
    "'execution_mode', fs.execution_mode, 'soil_age_days', fs.soil_age_days) "
    "FROM field_state fs WHERE fs.field_id = fields.field_id "
    "AND fs.tenant_id = fields.tenant_id) AS quality_state"
)


def _row_to_field_summary(r) -> FieldSummary:
    """صفّ DB → FieldSummary (يفكّ geometry لو رجعت نصّاً من JSONB)."""
    import json as _json

    def _opt(key):
        # عمود اختياري قد يغيب (صفّ قديم/اختبار) — None بدل KeyError
        try:
            return r[key]
        except (KeyError, IndexError):
            return None

    geom = r["geometry"]
    if isinstance(geom, str):
        try:
            geom = _json.loads(geom)
        except (ValueError, TypeError):
            geom = None
    return FieldSummary(
        field_id=r["field_id"],
        farm_id=r["farm_id"] or "",
        name_ar=r["name"],
        crop=r["crop"] or "—",
        area_ha=float(r["area_ha"]) if r["area_ha"] is not None else 0.0,
        quality_grade=field_quality_grade(_opt("quality_state")),
        health_summary_ar="—",
        soil_type=r["soil_type"],
        manager=r["manager"],
        field_code=_opt("field_code"),
        description=_opt("description"),
        water_source=_opt("water_source"),
        ownership_type=_opt("ownership_type"),
        country=_opt("country"),
        region=_opt("region"),
        lat=float(r["lat"]) if r["lat"] is not None else None,
        lon=float(r["lon"]) if r["lon"] is not None else None,
        geometry=geom,
    )


class FieldCreateRequest(BaseModel):
    """طلب إنشاء حقل من مضلّع مرسوم على الخريطة."""

    name: str = Field(min_length=1, max_length=100)
    crop: str | None = None
    soil_type: str | None = None
    manager: str | None = Field(default=None, max_length=100)
    geometry: dict  # GeoJSON Polygon: {"type":"Polygon","coordinates":[[[lon,lat],...]]}
    farm_id: str | None = None
    gov: str | None = None
    # حقول مُثراة (v33): اختياريّة. country/region تُكتشف آليّاً إن لم تُرسَل.
    field_code: str | None = Field(default=None, max_length=50)
    description: str | None = None
    water_source: str | None = Field(default=None, max_length=20)
    irrigation_type: str | None = Field(default=None, max_length=20)
    pivot: dict | None = (
        None  # canonical pivot params: center/radius/angles; backend generates polygon
    )
    ownership_type: str | None = Field(default=None, max_length=20)
    country: str | None = Field(default=None, max_length=60)
    region: str | None = Field(default=None, max_length=80)
    # Provenance for assisted boundaries (SAM2/manual/hybrid). Audit-only metadata; server filters it.
    boundary_metadata: dict | None = Field(default=None)


class FieldImportRequest(BaseModel):
    """طلب استيراد حدّ حقل من ملفّ (GeoJSON/KML) أو نقاط GPS بدل الرسم اليدويّ.

    format يحدّد المصدر: 'geojson'/'kml' يستخدمان content (نصّ الملفّ)؛ 'gps'
    يستخدم points ([[lon,lat],...] مسار المشي). بقيّة الحقول كـFieldCreateRequest
    (تُمرَّر لنفس مسار الحفظ المشترك).
    """

    format: Literal["geojson", "kml", "gps"]
    content: str | None = None
    points: list[list[float]] | None = None
    name: str = Field(min_length=1, max_length=100)
    crop: str | None = None
    soil_type: str | None = None
    manager: str | None = Field(default=None, max_length=100)
    farm_id: str | None = None
    gov: str | None = None
    field_code: str | None = Field(default=None, max_length=50)
    description: str | None = None
    water_source: str | None = Field(default=None, max_length=20)
    irrigation_type: str | None = Field(default=None, max_length=20)
    pivot: dict | None = (
        None  # canonical pivot params: center/radius/angles; backend generates polygon
    )
    ownership_type: str | None = Field(default=None, max_length=20)
    country: str | None = Field(default=None, max_length=60)
    region: str | None = Field(default=None, max_length=80)
    boundary_metadata: dict | None = Field(default=None)


def _row_to_field_detail(r) -> FieldDetail:
    """صفّ DB (مع الأعمدة المتقدّمة) → FieldDetail. يعيد استخدام تطبيع الملخّص ثمّ
    يضيف الأعمدة المتقدّمة (v37). NUMERIC من asyncpg يأتي Decimal ⇒ float للـJSON."""
    base = _row_to_field_summary(r)

    def _f(key):
        try:
            v = r[key]
        except (KeyError, IndexError):
            return None
        return float(v) if v is not None else None

    def _s(key):
        try:
            return r[key]
        except (KeyError, IndexError):
            return None

    def _i(key):
        try:
            v = r[key]
        except (KeyError, IndexError):
            return None
        return int(v) if v is not None else None

    return FieldDetail(
        **base.model_dump(),
        soil_ph=_f("soil_ph"),
        soil_ec=_f("soil_ec"),
        soil_om=_f("soil_om"),
        soil_n=_f("soil_n"),
        soil_p=_f("soil_p"),
        soil_k=_f("soil_k"),
        elevation_m=_f("elevation_m"),
        slope_pct=_f("slope_pct"),
        aspect=_s("aspect"),
        climate_zone=_s("climate_zone"),
        zone_key=_s("zone_key"),
        annual_rainfall_mm=_f("annual_rainfall_mm"),
        owner_name=_s("owner_name"),
        lease_years=_i("lease_years"),
        registry_no=_s("registry_no"),
        irrigation_type=_s("irrigation_type"),
        irrigation_efficiency_pct=_f("irrigation_efficiency_pct"),
        flow_rate_m3h=_f("flow_rate_m3h"),
        pump_type=_s("pump_type"),
        well_depth_m=_f("well_depth_m"),
        water_ec=_f("water_ec"),
        manager_user_id=_i("manager_user_id"),
        row_version=_i("row_version"),
        geometry_version=_i("geometry_version"),
    )


# أعمدة SELECT لقراءة الحقل التفصيليّة: أساس الملخّص + الأعمدة المتقدّمة (v37).
_FIELD_DETAIL_SELECT = (
    "field_id, farm_id, name, area_ha, crop, soil_type, manager, "
    "field_code, description, water_source, ownership_type, country, region, "
    "lat, lon, geometry, row_version, geometry_version, "
    + ", ".join(_FIELD_ADVANCED_COLUMNS)
    + ", "
    + _FIELD_QUALITY_SELECT
)


def _guard_merge_split_geometry(
    raw_geometry: object, *, country: str | None = None
) -> tuple[dict, float, tuple[float | None, float | None]]:
    """حارس هندسة موحَّد للدمج/الانقسام — نفس شكل خطأ _persist_field (422) عند الفشل.

    يُرجِع (geometry, area_ha, (lat, lon)). لا I/O — منطق تحقّق صرف عبر guard_field_geometry.
    """
    from api.gis_geometry_guard import field_geometry_error_detail, guard_field_geometry

    try:
        guarded = guard_field_geometry(raw_geometry, country=country)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=field_geometry_error_detail(exc),
        ) from exc
    return guarded.geometry, round(guarded.area_ha, 2), guarded.centroid


class FieldMergeRequest(BaseModel):
    """طلب دمج عدّة حقول مصدر في حقل واحد (الهندسة المدموجة محسوبة @turf في الواجهة)."""

    source_field_ids: list[str] = Field(min_length=2, max_length=50)
    name: str = Field(min_length=1, max_length=100)
    geometry: dict  # GeoJSON Polygon المدموج (اتّحاد @turf) — يتحقّق منه الخادم
    crop: str | None = None
    soil_type: str | None = None
    manager: str | None = Field(default=None, max_length=100)
    farm_id: str | None = None
    field_code: str | None = Field(default=None, max_length=50)
    description: str | None = None
    water_source: str | None = Field(default=None, max_length=20)
    irrigation_type: str | None = Field(default=None, max_length=20)
    ownership_type: str | None = Field(default=None, max_length=20)
    gov: str | None = None
    country: str | None = Field(default=None, max_length=60)
    region: str | None = Field(default=None, max_length=80)

    @field_validator("source_field_ids")
    @classmethod
    def _dedupe_sources(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("معرّفات الحقول المصدر مكرّرة")
        return v


class ChildField(BaseModel):
    """حقل وليد ناتج عن انقسام (اسم + هندسة @turf؛ المحصول اختياريّ يُورَّث/يُحدَّد)."""

    name: str = Field(min_length=1, max_length=100)
    geometry: dict  # GeoJSON Polygon للجزء (محسوب @turf) — يتحقّق منه الخادم
    crop: str | None = None
    soil_type: str | None = None
    manager: str | None = Field(default=None, max_length=100)
    field_code: str | None = Field(default=None, max_length=50)
    description: str | None = None
    water_source: str | None = Field(default=None, max_length=20)
    irrigation_type: str | None = Field(default=None, max_length=20)
    ownership_type: str | None = Field(default=None, max_length=20)


class FieldSplitRequest(BaseModel):
    """طلب انقسام حقل واحد إلى عدّة حقول وليدة (٢..١٠؛ كلّ وليد بهندسته @turf)."""

    source_field_id: str
    children: list[ChildField] = Field(min_length=2, max_length=10)


# طلبات تحليل صور الحقل — نُقِلا من routers/fields.py (راتشِت حجم الراوترات) كبقيّة نماذجه.
class FieldImageryBackfillProxyRequest(BaseModel):
    """Tenant-scoped platform proxy contract for raster historical imagery backfill.

    The browser must not receive ``X-Agent-Token``. The platform verifies field
    ownership, injects service credentials, and forwards this bounded payload to
    raster-service.
    """

    preset: str | None = None
    from_date: str | None = None
    to_date: str | None = None
    months: int | None = Field(default=None, ge=1, le=60)
    indices: list[str] | None = None
    max_cloud_pct: float | None = Field(default=None, ge=0, le=100)
    limit_per_month: int | None = Field(default=None, ge=1, le=10)
    apply_cloud_mask: bool | None = None
    clip_polygon_geojson: dict | None = None
    dry_run: bool | None = False
    # v9-F7: النَّسَب — إن مرّرته الواجهة يُحترَم؛ وإلّا يستنتجه الخادم من
    # field_geometry_history كي لا تبقى أصول backfill بـgeometry_revision=NULL.
    geometry_revision: int | None = None


class FieldImageryRefreshRequest(BaseModel):
    date: str | None = None
    # UI hotfix: قد تكون صفحة الأقمار تعرض حقلاً محمّلاً/مخزّناً محليّاً أو من
    # raster timeline قبل أن يوجد الصفّ في جدول fields لنفس المستأجر. لا نلفّق
    # هندسة؛ نقبل geometry صريحة من خيار الحقل المختار ونمرّرها إلى raster-service
    # بدل إسقاط التحليل بـ404. إذا لم تصل هندسة، يبقى 404 صادقاً.
    geometry: dict | None = None


class FieldImageryProcessDateRequest(BaseModel):
    """V8-05 PR2: طلب معالجة مشهد مفرد لتاريخٍ اختاره المستخدم (زرّ صريح، لا اختيار التاريخ)."""

    date: str
    index: str
    scene_id: str
    geometry: dict | None = None


# طلب تقييم انجراف الرشّ — نُقِل من routers/fields.py (راتشِت حجم الراوترات) كبقيّة نماذجه.
class _SensitiveZone(BaseModel):
    id: str | None = None
    type: str | None = None
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class DriftRiskRequest(BaseModel):
    """طلب تقييم انجراف الرشّ: مناطق حسّاسة يوفّرها العميل (لا تُخزَّن) + معاملات اختياريّة."""

    sensitive_zones: list[_SensitiveZone] = Field(default_factory=list, max_length=200)
    # تجاوز اتّجاه الريح (أرصاديّ)؛ None ⇒ يُشتقّ الاتّجاه السائد من السجلّ التاريخيّ في المسار.
    wind_from_deg: float | None = Field(default=None, ge=0, le=360)
    years: int = Field(default=3, ge=1, le=10)
    max_distance_m: float = Field(default=200.0, gt=0, le=5000)
    half_angle_deg: float = Field(default=30.0, gt=0, le=90)


# ─── حقيقة التنفيذ في سجلّ العمليّات: تنفيذٌ في المستقبل ليس تنفيذاً ───
# سماحُ يومٍ واحد لفروق المناطق الزمنيّة (عميلٌ متقدّم على UTC الخادم).
_PERFORMED_ON_FUTURE_TOLERANCE_DAYS = 1


def reject_future_performed_on(performed: date | None) -> None:
    """تنفيذٌ في المستقبل ليس تنفيذاً: كان يُسجَّل `done` فيدخل الدفتر والكلفة والتعلّم (422)."""
    if performed is None:
        return
    latest = datetime.now(UTC).date() + timedelta(days=_PERFORMED_ON_FUTURE_TOLERANCE_DAYS)
    if performed > latest:
        raise HTTPException(
            status_code=422,
            detail={
                "message_ar": "تاريخ التنفيذ في المستقبل — سجّل العمليّة مُخطَّطة (scheduled_for)",
                "code": "performed_on_in_future",
            },
        )


_CREATE_ONLY_FIELDS = ("activity_type", "title_ar", "scheduled_for", "season_id")
_LIFECYCLE_FIELDS = (
    "transition",
    "expected_version",
    "executed_at",
    "actual_quantity",
    "actual_unit",
    "actual_product",
    "actual_cost",
    "reason",
)
# details في أمر دورة الحياة: تجاوز PHI في إنجازٍ أو تصحيح فقط (الفعليّات حقول صريحة، والملاحظة
# تُرفَض لأنّها لا تُحفَظ: سبب الإلغاء والتصحيح في reason).
_LIFECYCLE_DETAIL_KEYS = frozenset({"phi_override", "phi_override_reason"})


def _finite_input(value):
    """NaN/Infinity ⇒ 422 مباشرةً: ValidationError تُعيد القيمة في جسم الخطأ فيفشل ترميزه (500)."""
    if isinstance(value, float) and not math.isfinite(value):
        raise HTTPException(
            status_code=422,
            detail={
                "message_ar": "الكمّيّة والكلفة رقمٌ غير سالب ومحدود",
                "code": "activity_amount_invalid",
            },
        )
    return value


_Amount = Annotated[float, BeforeValidator(_finite_input), Field(ge=0, allow_inf_nan=False)]


class ActivityWriteRequest(KeepsUndeclaredKeys, ActivityCreateRequest):
    """جسم ``POST /api/v1/fields/{field_id}/activities`` (ACTIVITY-LIFECYCLE-CREATE-ONLY-01).

    بلا ``activity_id``: إنشاء كما كان (201، جسم ActivityCreateRequest حرفيّاً). مع
    ``activity_id``: أمر دورة حياة على الصفّ نفسه (200): ``start`` / ``complete`` /
    ``cancel`` / ``skip`` / ``correct``، بنسخةٍ متوقَّعة إلزاميّة (تزامن متفائل). لا مسار
    جديد: ميزانيّة مسارات النطاق شبه ممتلئة، فامتدّ المسار القائم.
    """

    activity_type: str | None = None  # type: ignore[assignment]  # إلزاميّ للإنشاء فقط
    activity_id: str | None = Field(default=None, min_length=1, max_length=50)
    transition: Literal["start", "complete", "cancel", "skip", "correct"] | None = None
    expected_version: int | None = Field(default=None, ge=1)
    executed_at: datetime | None = None
    actual_quantity: _Amount | None = None
    actual_unit: str | None = Field(default=None, min_length=1, max_length=20)
    actual_product: str | None = Field(default=None, min_length=1, max_length=120)
    actual_cost: _Amount | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _one_shape(self):
        if self.activity_id is None:
            sent = [f for f in _LIFECYCLE_FIELDS if getattr(self, f) is not None]
            if sent:
                raise ValueError(f"lifecycle fields need activity_id: {sent}")
            if not self.activity_type:
                raise ValueError("activity_type is required to create an activity")
            return self
        if self.transition is None or self.expected_version is None:
            raise ValueError("a lifecycle command needs transition and expected_version")
        sent = [f for f in _CREATE_ONLY_FIELDS if getattr(self, f) is not None]
        if sent:
            raise ValueError(f"a lifecycle command does not carry create fields: {sent}")
        extra = set(self.details or {}) - _LIFECYCLE_DETAIL_KEYS
        if extra:
            raise ValueError(f"lifecycle details accept only {sorted(_LIFECYCLE_DETAIL_KEYS)}")
        if self.details and self.transition not in ("complete", "correct"):
            raise ValueError("only complete and correct carry a PHI override")
        return self

    @property
    def is_lifecycle(self) -> bool:
        return self.activity_id is not None

    def create_request(self) -> ActivityCreateRequest:
        """الإنشاء بجسمه القديم حرفيّاً (بصمة Idempotency المخزَّنة سابقاً لا تتغيّر)."""
        return ActivityCreateRequest(
            **self.model_dump(include=set(ActivityCreateRequest.model_fields))
        )

    def actuals(self) -> dict:
        """القيم الفعليّة المُرسَلة فقط (None مُسقَطة)."""
        return {
            k: v
            for k, v in {
                "actual_quantity": self.actual_quantity,
                "actual_unit": self.actual_unit,
                "actual_product": self.actual_product,
                "actual_cost": self.actual_cost,
            }.items()
            if v is not None
        }

    def execution_date(self) -> date | None:
        """تاريخ التنفيذ للإنجاز/التصحيح: performed_on، أو يوم executed_at، أو اليوم للإنجاز.

        تاريخ مستقبليّ ⇒ 422 (يطابق الإنشاء)؛ performed_on يخالف يوم executed_at ⇒ 422."""
        performed = None
        if self.performed_on is not None:
            try:
                performed = date.fromisoformat(self.performed_on.strip())
            except ValueError as e:
                raise HTTPException(
                    status_code=400, detail="تاريخ التنفيذ غير صالح (YYYY-MM-DD)"
                ) from e
        if self.executed_at is not None:
            day = self.executed_at.date()
            if performed is not None and performed != day:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "message_ar": "تاريخ التنفيذ يخالف لحظة التنفيذ",
                        "code": "performed_on_mismatch",
                    },
                )
            performed = day
        if performed is None and self.transition == "complete":
            performed = datetime.now(UTC).date()
        reject_future_performed_on(performed)
        return performed


class ActivityLifecycleSummary(ActivitySummary):
    """ActivitySummary + دورة الحياة (v319): النسخة ومن/متى والفعليّات وسجلّ المدخلات."""

    version: int | None = None
    started_at: str | None = None
    started_by: str | None = None
    completed_at: str | None = None
    completed_by: str | None = None
    cancelled_at: str | None = None
    cancelled_by: str | None = None
    status_reason: str | None = None
    actuals: dict | None = None
    input_journal: list = Field(default_factory=list)


# ─── قفل الحدود ورفض التداخل تحت المعاملة — نُقلا من api/routers/fields.py (حدّ حجم الراوتر) ───


async def _lock_field_boundaries(conn, tenant_id: str) -> None:
    # A separate statement under READ COMMITTED makes the subsequent lookup see
    # the previous writer's commit, even when both started against an empty area.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('fields.geometry:' || $1::uuid::text, 0))",
        tenant_id,
    )


async def _lock_and_reject_field_overlap(
    conn, tenant_id: str, geometry: dict, exclude_field_id: str | None = None
) -> None:
    """Serialise the tenant's geometry writers, then refuse a significant overlap (409).

    Every path that rewrites an existing field's geometry (PATCH, revert) uses this, so a
    revert into space another field took meanwhile cannot store two overlapping fields.
    """
    await _lock_field_boundaries(conn, tenant_id)
    await _reject_field_overlap(conn, tenant_id, geometry, exclude_field_id)


async def _reject_field_overlap(
    conn, tenant_id: str, geometry: dict, exclude_field_id: str | None = None
) -> None:
    import asyncpg

    # منع تداخل الهندسة مع حقول المستأجِر (ST_Intersects على عمود geom المفهرس
    # GiST — v43) — يكشف أيضاً «النسخ» الهندسيّة ولو اختلف الاسم. يتطلّب PostGIS؛
    # تدهور رشيق فقط عند غيابه (دالّة/نوع غير معرّف)؛ أيّ خطأ DB آخر ⇒ 503.
    try:
        # An optional PostGIS error must roll back only the overlap query.
        async with conn.transaction():
            overlaps = await conn.fetch(
                """
                SELECT field_id, name,
                       ST_Area(ST_Intersection(
                           ST_GeomFromGeoJSON($1), geom
                       )::geography) AS overlap_m2
                FROM fields
                WHERE tenant_id = $2::uuid AND geom IS NOT NULL
                  AND ST_Intersects(ST_GeomFromGeoJSON($1), geom)
                  AND field_id IS DISTINCT FROM $3::text
                ORDER BY overlap_m2 DESC NULLS LAST
                LIMIT 5
                """,
                _json.dumps(geometry),
                tenant_id,
                exclude_field_id,
            )
    except (
        asyncpg.UndefinedFunctionError,
        asyncpg.UndefinedObjectError,
        asyncpg.UndefinedColumnError,
    ) as ovl_err:
        # PostGIS غير مُثبَّت (دوال/نوع geometry غير معرّفة) — تخطٍّ رشيق فقط هنا.
        logging.warning("تخطّي فحص تداخل الحقول — PostGIS غير متاح: %s", ovl_err)
        overlaps = []
    significant = _significant_overlaps(overlaps, _MIN_FIELD_OVERLAP_M2)
    if significant:
        top = significant[0]
        raise HTTPException(
            status_code=409,
            detail={
                "message_ar": (
                    f"حدود الحقل تتداخل مع «{top['name']}» "
                    f"(~{top['overlap_m2']:.0f} م²). صحّح الحدود."
                ),
                "code": "field_geometry_overlap",
                "overlaps": [
                    {
                        "field_id": o["field_id"],
                        "name": o["name"],
                        "overlap_m2": round(o["overlap_m2"] or 0.0, 1),
                    }
                    for o in significant
                ],
            },
        )


FIELD_LIST_MAX_PAGE = 200
_FIELD_SEARCH_COLUMNS = ("name", "crop", "field_code", "region", "country")
_FIELD_LIST_TOTALS_SQL = (
    "SELECT count(*) AS field_count, coalesce(sum(area_ha), 0) AS area_ha, "
    "count(DISTINCT crop) FILTER (WHERE crop IS NOT NULL AND crop <> '') AS crop_count, "
    "count(*) FILTER (WHERE EXISTS (SELECT 1 FROM field_state fs "
    "WHERE fs.field_id = fields.field_id AND fs.tenant_id = fields.tenant_id "
    "AND fs.validity = 'valid' AND fs.execution_mode = 'auto')) AS ready_count "
    "FROM fields WHERE tenant_id = $1::uuid"
)


def field_list_query(
    tenant_id: str, *, q: str | None, include_geometry: bool
) -> tuple[str, str, list]:
    """``(select, where, args)`` for the field list. Search text is always a bound parameter."""
    geometry = "geometry" if include_geometry else "NULL::jsonb AS geometry"
    select = (
        "SELECT field_id, farm_id, name, area_ha, crop, soil_type, manager, "
        "field_code, description, water_source, ownership_type, country, region, "
        f"lat, lon, {geometry}, {_FIELD_QUALITY_SELECT} FROM fields"
    )
    where, args = "WHERE tenant_id = $1::uuid", [tenant_id]
    term = (q or "").strip()
    if term:
        # ILIKE wildcards in the user's text are literals, not patterns.
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        args.append(f"%{escaped}%")
        where += " AND (" + " OR ".join(f"{c} ILIKE $2" for c in _FIELD_SEARCH_COLUMNS) + ")"
    return select, where, args


class FieldListParams:
    """Query parameters of the field list (PERF-03)."""

    def __init__(
        self,
        limit: int | None = None,
        offset: int = 0,
        q: str | None = Query(None, max_length=120),
        include_geometry: bool = True,
    ):
        self.limit, self.offset, self.q, self.include_geometry = limit, offset, q, include_geometry


async def read_field_list(
    conn, tenant_id: str, page: FieldListParams
) -> list[FieldSummary] | FieldListPage:
    """The tenant's fields ordered by ``(name, field_id)``: one page with ``limit``, else all.

    With ``limit`` (1..200) the answer is ``{items, total, limit, next_cursor, totals}``; ``q``
    searches on the server and ``include_geometry=false`` leaves the polygons out. ``totals``
    cover the whole tenant whatever the page or the search, so a page is never read as the farm.
    """
    limit, offset = page.limit, page.offset
    select, where, args = field_list_query(
        tenant_id, q=page.q, include_geometry=page.include_geometry
    )
    order = "ORDER BY name, field_id"
    if limit is None:
        rows = await conn.fetch(f"{select} {where} {order}", *args)  # noqa: S608 — fixed fragments, bound values
        return [_row_to_field_summary(r) for r in rows]
    eff_limit = max(1, min(int(limit), FIELD_LIST_MAX_PAGE))
    eff_offset = max(0, int(offset))
    total = int(await conn.fetchval(f"SELECT count(*) FROM fields {where}", *args) or 0)  # noqa: S608
    totals = await conn.fetchrow(_FIELD_LIST_TOTALS_SQL, tenant_id)
    rows = await conn.fetch(
        f"{select} {where} {order} LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}",  # noqa: S608
        *args,
        eff_limit,
        eff_offset,
    )
    items = [_row_to_field_summary(r) for r in rows]
    return FieldListPage(
        items=items,
        total=total,
        limit=eff_limit,
        next_cursor=str(eff_offset + eff_limit) if eff_offset + len(items) < total else None,
        totals=FieldListTotals(
            field_count=int(totals["field_count"]),
            area_ha=float(totals["area_ha"]),
            crop_count=int(totals["crop_count"]),
            ready_count=int(totals["ready_count"]),
        ),
    )
