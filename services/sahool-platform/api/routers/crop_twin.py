"""api/routers/crop_twin.py — حالة المحصول الموحّدة (Crop Twin Compose)

# DECISION-PATH: preview — تركيب حالة محصول مقروءة (compose، dry-run) على مدخلات
# يمرّرها المستدعي. لا يُوزَّع للتنفيذ؛ يُغذّي العرض/التخطيط لا التنفيذ المباشر.
# المسار القانونيّ للتنفيذ هو field_intelligence_coordinator.run_field_intelligence.

نقطة **تركيب** تكشف `crop_twin` الحاليّ كحالة محصول مقروءة في استجابة واحدة:
فينولوجيا + Kc ديناميكيّ من NDVI + حالة الماء (منطقة الجذور) + حالة العنصر (الامتصاص)
+ أعلام الإجهاد + جودة المدخلات. لا محرّك جديد — تجمع وحدات قائمة فقط:
  soil_water ⇒ kc_from_ndvi ⇒ crop_twin_state ⇒ assess_data_quality.

**POST /compose** عمداً لا GET: الحالة **حساب على مدخلات مركّبة** (طقس/تربة/NDVI/إدارة)
يمرّرها المستدعي — وما دام خطّ field-state لم يصر مصدر حقيقة حيّاً، فـGET قد يوحي
بلقطة حيّة وهي ليست كذلك بعد. GET /{field_id} يأتي لاحقاً عند اكتمال المصدر الحيّ.

محفوظ النمط: `Depends(get_current_user)` (يمرّ حارس المصادقة)، نموذج self-contained.
"""

from __future__ import annotations

import json
import os

import asyncpg
from core.canonical_schemas import UserSchema
from core.crop_intelligence import build_canonical_spectral_state
from core.economic_state import economic_state
from core.gdd_phenology import valid_temperature_pair
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from api import farm_scope
from api.api_models import KeepsUndeclaredKeys
from api.crop_decision_bridge import CANDIDATE_DECISION_TYPE, submit_crop_decision_candidate
from api.crop_twin import TwinDay, crop_twin_state
from api.data_quality import assess_data_quality
from api.decision_lineage import ensure_decision_id, lineage_stage
from api.decision_service_client import cited_advice
from api.decision_sor_mode import crop_twin_direct_decision_enabled
from api.evidence_policy import RequestNdvi
from api.irrigation_method import gross_irrigation_mm, method_profile
from api.irrigation_mpc import ForecastDay, plan_irrigation
from api.irrigation_policy import PolicyContext, resolve_policy
from api.platform_runtime import get_current_user, tenant_connection
from api.season_simulation import crop_gdd_policy
from api.soil_hydraulic_client import read_reclamation_context
from api.soil_water import soil_water_params
from api.unified_decision import unified_decision
from api.water_balance import kc_from_ndvi, kc_map_for_crop
from api.weather_service_client import get_gdd_product
from shared.knowledge.georag_evidence import fetch_scoped_annotations, scope_annotations

router = APIRouter()

# Kc من بطاقة المحصول عبر ``kc_map_for_crop`` (PARALLEL-TAW-AND-KC-TABLES-DISAGREE-01):
# لا منحنى عامّ محلّيّ هنا — الاحتياطيّ للمحصول بلا بطاقة هو GENERIC_STAGE_KC القانونيّ.

# DECISION-CENTER-UNIFY-01 (شريحة Composer — المُحلِّل الطيفيّ الخادميّ):
# للحقول الحقيقيّة، الطيف الحاكم يجب أن يُجلَب خادميّاً من raster-service القانونيّ
# لا أن يُوثَق من مدخلات العميل. راية default-off (نمط سهول): التفعيل قرار تشغيليّ.
#
# `_resolve_server_spectral` انتقل إلى `api/canonical_spectral_state.py` بلا تغيير سلوك:
# كان يعيش هنا وحده، فبقي `routers/internal_service.py` يُمرّر `spectral=None` رغم توفّر
# مُحلِّل عامل (P0-2). يُستورَد بالاسم كي يبقى ترقيعه في الاختبارات على هذه الوحدة عاملاً.
from api.canonical_spectral_state import resolve_canonical_spectral_state  # noqa: E402


def compose_server_authoritative_spectral_enabled() -> bool:
    """راية تفعيل جلب الطيف الحاكم خادميّاً (افتراض معطَّل — سلوك التشغيل بلا تغيير
    حتى يُفعِّلها المشغّل). عند التعطيل يبقى المسار كما هو (مدخلات العميل للمعاينة)."""
    return os.getenv("COMPOSE_SERVER_AUTHORITATIVE_SPECTRAL_ENABLED", "0").strip().lower() in {
        "1",
        "true",
        "yes",
    }


class ComposeForecastDay(BaseModel):
    t_min_c: float
    t_max_c: float
    et0_mm: float
    kc: float | None = None  # إن غاب ويُتاح ndvi ⇒ يُشتقّ Kc ديناميكيّاً
    rain_mm: float = 0.0
    irrigation_mm: float = 0.0
    runoff_mm: float = 0.0


class ComposeSoil(BaseModel):
    texture: str | None = None
    root_depth_m: float | None = None
    raw_fraction: float = 0.5
    taw_mm: float | None = None


class ComposeManagement(BaseModel):
    target_uptake_kg_ha: float = 0.0
    initial_depletion_mm: float = 0.0
    auto_irrigate: bool = False


class CropTwinComposeRequest(BaseModel):
    field_id: str | None = None
    season_id: str | None = None
    crop: str | None = None
    stage: str = "mid"
    forecast: list[ComposeForecastDay] = Field(default_factory=list)
    ndvi: RequestNdvi | None = None
    ndre: float | None = None
    ndmi: float | None = None
    msi: float | None = None
    spectral_acquisition_date: str | None = None
    spectral_temporal_compatible: bool | None = None
    spectral_product_ids: list[str] = Field(default_factory=list)
    spectral_quality_status: str | None = None
    soil: ComposeSoil = Field(default_factory=ComposeSoil)
    management: ComposeManagement = Field(default_factory=ComposeManagement)


async def _compose_state(req: CropTwinComposeRequest, *, tenant_id: str | None = None) -> dict:
    """تركيب مشترك: soil_water ⇒ Kc ديناميكيّ ⇒ نواة GDD من المحرّك ⇒ crop_twin ⇒ quality.

    WS-C.1c Zero-Legacy: نواة GDD تُجلَب من محرّك الطقس (method="modified"، نفس عتبات النموذج
    عبر ``crop_gdd_policy``) وتُحقَن في ``crop_twin_state`` — لا ``gdd_day`` محلّيّ. تعذّر المحرّك
    ⇒ 503 fail-closed. يعيد القطع التي تحتاجها نقطتا compose وdecision (تفادي تكرار الغراء).

    DECISION-CENTER Composer: عند تفعيل الراية + حقل حقيقيّ، يُجلَب الطيف الحاكم
    (NDVI/الطيف) خادميّاً من raster-service ويحلّ محلّ مدخلات العميل (لا وثوق بها في
    المسار الحاكم). fail-soft: تعذّر الجلب ⇒ يُستخدَم مدخل العميل مع تعليم
    ``client_supplied_spectral_unverified`` في الجودة (شفافيّة، لا اختلاق).
    """
    if any(not valid_temperature_pair(d.t_min_c, d.t_max_c) for d in req.forecast):
        raise HTTPException(status_code=422, detail={"reason": "invalid_daily_temperature"})

    soil_in = req.soil
    sp = soil_water_params(
        soil_in.texture, root_depth_m=soil_in.root_depth_m, raw_fraction=soil_in.raw_fraction
    )
    taw_mm = soil_in.taw_mm if soil_in.taw_mm is not None else sp["taw_mm"]

    # DECISION-CENTER Composer — سلطة الطيف الخادميّة (default-off).
    spectral_provenance = "client"
    spec_ndvi, spec_ndre, spec_ndmi, spec_msi = req.ndvi, req.ndre, req.ndmi, req.msi
    spec_acq_date = req.spectral_acquisition_date
    spec_product_ids = req.spectral_product_ids
    spec_quality = req.spectral_quality_status
    spec_temporal_compat = req.spectral_temporal_compatible
    spectral_state = None
    if compose_server_authoritative_spectral_enabled() and req.field_id:
        spectral_state = await resolve_canonical_spectral_state(
            field_id=req.field_id, tenant_id=tenant_id
        )
        if spectral_state is not None:
            spectral_provenance = "raster-service"
            spec_ndvi = spectral_state["indices"]["ndvi"]
            spec_product_ids = spectral_state["evidence_ids"]

    # Kc ديناميكيّ من NDVI (تطعيم fAPAR بين البدئيّ والذروة) أو ثابت للمرحلة.
    kc_map, _ = kc_map_for_crop(req.crop)
    dyn_kc, kc_fapar = kc_from_ndvi(spec_ndvi, kc_map, req.stage)

    def _kc(d: ComposeForecastDay) -> float:
        return d.kc if d.kc is not None else dyn_kc

    days = [
        TwinDay(
            t_min_c=d.t_min_c,
            t_max_c=d.t_max_c,
            et0_mm=d.et0_mm,
            kc=_kc(d),
            rain_mm=d.rain_mm,
            irrigation_mm=d.irrigation_mm,
            runoff_mm=d.runoff_mm,
        )
        for d in req.forecast
    ]

    if spectral_state is None:
        spectral_state = build_canonical_spectral_state(
            ndvi=spec_ndvi,
            ndre=spec_ndre,
            ndmi=spec_ndmi,
            msi=spec_msi,
            acquisition_date=spec_acq_date,
            product_ids=spec_product_ids,
            quality_status=spec_quality,
            temporal_compatible=spec_temporal_compat,
        )

    # نواة GDD من محرّك الطقس (method="modified"، نفس عتبات النموذج) — لا gdd_day محلّيّ.
    # تعذّر المحرّك ⇒ 503 fail-closed. عتبات المحصول من crop_gdd_policy (سياسة Season).
    gdd_base, gdd_cutoff = crop_gdd_policy(req.crop)
    try:
        gdd_engine = await get_gdd_product(
            daily_t_min=[d.t_min_c for d in days],
            daily_t_max=[d.t_max_c for d in days],
            base_c=gdd_base,
            upper_cutoff_c=gdd_cutoff,
            method="modified",
        )
    except HTTPException as exc:
        if exc.status_code in (502, 503, 504):
            raise HTTPException(
                status_code=503,
                detail="weather-engine GDD unavailable — fail-closed (no local GDD fallback)",
            ) from exc
        raise
    gdd_override = gdd_engine.get("daily_gdd")

    twin = crop_twin_state(
        req.crop,
        days,
        taw_mm=taw_mm,
        raw_fraction=soil_in.raw_fraction,
        target_uptake_kg_ha=req.management.target_uptake_kg_ha,
        initial_depletion_mm=req.management.initial_depletion_mm,
        auto_irrigate=req.management.auto_irrigate,
        field_id=req.field_id,
        season_id=req.season_id,
        spectral_state=spectral_state,
        source_ids=spec_product_ids,
        gdd_daily_override=gdd_override,
        gdd_product=gdd_engine,
    )

    twin["phenology"]["input_basis"] = "caller_forecast"

    # جودة المدخلات (نفس صدق irrigation-plan): افتراضات متحقَّقة خادميّاً.
    assumptions = ["uncalibrated_model", "no_moisture_sensor"]
    if soil_in.taw_mm is None and not sp["texture_known"]:
        assumptions.insert(0, "default_soil")
    if soil_in.taw_mm is None and (soil_in.root_depth_m is None or soil_in.root_depth_m <= 0):
        assumptions.append("estimated_root_depth")
    quality = assess_data_quality(assumptions)
    # Composer: إن حاولنا السلطة الخادميّة وفشلت واستُخدم طيف العميل ⇒ تعليمه صراحةً
    # كغير-متحقَّق (شفافيّة، لا اختلاق سلطة). حقل مخصّص لا وسمٌ محكوم في assess_data_quality.
    spectral_unverified = bool(
        spectral_provenance == "client"
        and any(v is not None for v in (spec_ndvi, spec_ndre, spec_ndmi, spec_msi))
    )

    return {
        "twin": twin,
        "sp": sp,
        "taw_mm": taw_mm,
        "raw_fraction": soil_in.raw_fraction,
        "dyn_kc": dyn_kc,
        "kc_fapar": kc_fapar,
        "quality": quality,
        "kc_of": _kc,  # لإعادة استخدام Kc الفعّال في خطّة الريّ
        "gdd_product": gdd_engine,  # WX-10.6: منتج GDD القانونيّ (نَسَب صريح لمرشّح القرار)
        # Composer: مصدر الطيف الحاكم (raster-service خادميّاً أو client للمعاينة)
        # + هل استُخدم طيف عميل بعد فشل السلطة الخادميّة (شفافيّة).
        "spectral_provenance": spectral_provenance,
        "spectral_unverified": spectral_unverified,
        "effective_ndvi": spec_ndvi,
    }


@router.post("/api/v1/crop-twin/compose")
async def compose_crop_twin(
    req: CropTwinComposeRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يركّب حالة المحصول الموحّدة من مدخلات الطقس/التربة/NDVI/الإدارة — نقيّ في جوهره.

    صدق: Kc ديناميكيّ من NDVI إن توفّر وإلّا ثابت للمرحلة؛ كلّ القيم موسومة
    calibrated=False مع quality/assumptions صريحة (لا لقطة حيّة مُدّعاة).
    """
    st = await _compose_state(req, tenant_id=str(user.tenant_id) if user.tenant_id else None)
    twin = st["twin"]

    stress_flags: list[dict] = []
    if twin["water"]["needs_irrigation"]:
        stress_flags.append({"code": "water_deficit", "label_ar": "عجز مائيّ — الريّ مستحقّ"})
    if twin["phenology"]["past_maturity"]:
        stress_flags.append({"code": "past_maturity", "label_ar": "تجاوز النضج المتوقّع"})

    return {
        "field_id": req.field_id,
        "crop": twin["crop"],
        "crop_known": twin["crop_known"],
        "dynamic_kc": round(st["dyn_kc"], 3),
        "kc_fapar": round(st["kc_fapar"], 3) if st["kc_fapar"] is not None else None,
        "kc_source_ar": "ديناميكيّ من NDVI"
        if st["effective_ndvi"] is not None
        else f"ثابت للمرحلة ({req.stage})",
        "spectral_provenance": {
            "source": st["spectral_provenance"],
            "unverified": st["spectral_unverified"],
        },
        "preview_only": True,
        "decision_authority": "none",
        "crop_twin": twin,
        "crop_intelligence": twin.get("crop_intelligence"),
        "spectral_state": twin.get("crop_intelligence", {}).get("spectral"),
        "phenology": twin["phenology"],
        "water_state": twin["water"],
        "nutrient_state": twin["nutrient"],
        "stress_flags": stress_flags,
        "quality": st["quality"],
        "calibrated": False,
        "assumptions": st["quality"]["assumptions"],
        "warnings_ar": twin["warnings_ar"],
    }


class CropDecisionCandidateRequest(CropTwinComposeRequest, KeepsUndeclaredKeys):
    """WX-10.6 — طلب مرشّح قرار = طلب التركيب + راية الإرسال.

    ``submit=False`` (افتراضيّ) ⇒ preview فقط لا كتابة. ``submit=True`` ⇒ إنشاء مرشّح
    ``pending_approval`` في decision-service (fail-closed).
    """

    submit: bool = False


@router.post("/api/v1/crop-twin/decision-candidate")
async def crop_decision_candidate_endpoint(
    req: CropDecisionCandidateRequest,
    user: UserSchema = Depends(get_current_user),
):
    """WX-10.6 — يحوّل تفسير Crop Intelligence إلى **مرشّح قرار قابل للمراجعة** يملكه
    decision-service، لا قراراً نهائيّاً.

    المسار: Canonical GDD → Crop Intelligence → **Decision Candidate** → Human/Policy
    Approval → Decision-Service SoR. حدود الملكيّة: Crop Intelligence يفسّر الأدلة؛
    decision-service يملك القرار وسجلّ الموافقة. ``submit=False`` ⇒ preview بلا كتابة؛
    ``submit=True`` ⇒ مرشّح ``pending_approval`` فقط. **لا تنفيذ تلقائيّ** (لا auto-approve /
    dispatch / task / أمر معدّات / تحويل مباشر لتوصية نهائيّة). fail-closed عند غياب الأدلة /
    نَسَب ناقص / مستهلِك غير decision-service / فشل الخدمة أو ردّ لا يُثبت الحفظ الآمِر.

    الثابت الحرجّ: نَسَب المرشّح في preview == نَسَبه في submit لنفس المدخلات (يُبنى مرّة
    واحدة؛ submit لا يعيد بناءه ولا يُغيّر الأدلة).

    DECISION-CENTER-UNIFY-01 (fail-closed افتراضيّاً): ``submit=True`` مرفوض ما لم
    يُفعَّل ``CROP_TWIN_DIRECT_DECISION_ENABLED`` — مرشّح مبنيّ على مدخلات العميل غير
    الموثَّقة يجب ألّا يُدفَع لمركز القرار حتى يُبنى جامع canonical خادميّ.
    """
    if req.submit and not crop_twin_direct_decision_enabled():
        raise HTTPException(
            status_code=403,
            detail=(
                "candidate submit is disabled (DECISION-CENTER-UNIFY-01): this path builds "
                "the candidate from client-supplied inputs, which must not be pushed to the "
                "decision center. Preview (submit=false) only."
            ),
        )
    # ADR-0055: a submitted candidate that cites advice carries its verified receipt, or is refused.
    advice = None
    if req.submit:
        beside = {**req.beside(), "decision_type": CANDIDATE_DECISION_TYPE}
        advice = await cited_advice({}, user=user, field_id=req.field_id, beside=beside)
    st = await _compose_state(req, tenant_id=str(user.tenant_id) if user.tenant_id else None)
    twin = st["twin"]
    crop_intelligence = twin.get("crop_intelligence")
    if not isinstance(crop_intelligence, dict):
        # fail-closed: بلا تفسير Crop Intelligence لا يُبنى مرشّح.
        raise HTTPException(
            status_code=422, detail="crop_intelligence unavailable — no candidate (fail-closed)"
        )
    submit = submit_crop_decision_candidate
    if req.submit:  # a preview writes nothing
        submit = farm_scope.granted(user, submit, field_id=req.field_id)
    try:
        return await submit(
            crop_intelligence,
            gdd_product=st.get("gdd_product"),
            # DECISION-CENTER-UNIFY-01: relay the spectral trust basis (server-authoritative
            # vs client-supplied-unverified) onto the candidate so decision-service sees it.
            spectral_provenance={
                "source": st.get("spectral_provenance", "unknown"),
                "unverified": bool(st.get("spectral_unverified", False)),
            },
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            submit=req.submit,
            created_by=user.user_id,
            advice=advice,
            # W2-02: crop identity for the AC-1 lineage (cultivar from the season's owner).
            crop=req.crop,
            cultivar_id=await _season_cultivar(user, req.season_id) if req.submit else None,
        )
    except ValueError as exc:
        # fail-closed: أدلة/نَسَب/حدود ناقصة أو غير متسقة ⇒ رفض واضح لا 5xx خام.
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class GeoRAGPointQuery(BaseModel):
    longitude: float = Field(ge=-180, le=180, strict=True)
    latitude: float = Field(ge=-90, le=90, strict=True)
    query: str = Field(min_length=1, max_length=1000, pattern=r"\S")


class CropDecisionRequest(CropTwinComposeRequest):
    """طلب القرار الموحّد = طلب التركيب + سياسة الريّ وقيوده."""

    georag: GeoRAGPointQuery | None = None
    policy: str = "water_saving"
    max_application_mm: float | None = None
    season_budget_mm: float | None = None
    water_price_per_m3: float | None = None
    yield_value_per_ha: float | None = None
    decision_id: str | None = None  # نَسَب: يُمرَّر لإعادة استخدام السلسلة، أو يُسَكّ جديداً


async def _field_at_point(
    conn, tenant_id: str, longitude: float, latitude: float
) -> tuple[str, dict]:
    """Resolve a unique stored field polygon under the authenticated tenant transaction."""
    rows = await conn.fetch(
        """SELECT field_id, ST_AsGeoJSON(geom, 15) AS geometry
             FROM fields
            WHERE tenant_id = $1::uuid
              AND GeometryType(geom) IN ('POLYGON', 'MULTIPOLYGON')
              AND ST_IsValid(geom)
              AND ST_Covers(geom, ST_SetSRID(ST_MakePoint($2, $3), 4326))
            LIMIT 2""",
        tenant_id,
        longitude,
        latitude,
    )
    if not rows:
        raise HTTPException(404, "georag_point_outside_fields")
    if len(rows) != 1:
        raise HTTPException(409, "georag_point_matches_multiple_fields")
    return rows[0]["field_id"], json.loads(rows[0]["geometry"])


async def _preview_spatial_context(req: CropDecisionRequest, user: UserSchema):
    req, context = await _point_context(req, user)
    read = await read_reclamation_context(user, req.field_id)
    if read:
        geometry, evidence = read
        context.setdefault("field_geometry", geometry)
        context.update(
            field_id=req.field_id, tenant_id=str(user.tenant_id), reclamation_evidence=evidence
        )
    return req, context


async def _point_context(req: CropDecisionRequest, user: UserSchema):
    """Resolve the point before field-dependent composition; release the DB before retrieval."""
    if req.georag is None:
        return req, {}
    if not user.tenant_id:
        raise HTTPException(403, "georag_tenant_required")
    tenant_id = str(user.tenant_id)
    try:
        async with tenant_connection(user) as conn:
            field_id, geometry = await _field_at_point(
                conn, tenant_id, req.georag.longitude, req.georag.latitude
            )
    except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
        raise HTTPException(503, "georag_field_lookup_unavailable") from exc
    if req.field_id is not None and req.field_id != field_id:
        raise HTTPException(422, "georag_point_field_mismatch")
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if token:
        evidence = await run_in_threadpool(
            fetch_scoped_annotations,
            tenant_id=tenant_id,
            field_id=field_id,
            field_geometry=geometry,
            query=req.georag.query,
            headers={"X-Agent-Token": token},
        )
    else:
        evidence = scope_annotations(
            [],
            tenant_id=tenant_id,
            field_id=field_id,
            field_geometry=geometry,
            retrieval_error="georag_retrieval_unavailable",
        )
    return req.model_copy(update={"field_id": field_id}), {
        "field_id": field_id,
        "tenant_id": tenant_id,
        "field_geometry": geometry,
        "georag_evidence": evidence,
    }


async def compose_crop_decision(
    req: CropDecisionRequest,
    user: UserSchema = Depends(get_current_user),
):
    """قرار المحصول الموحّد: ريّ + تسميد + مخاطر + ثقة من حالة محصول واحدة — تركيب نقيّ.

    يجمع crop_twin + خطّة الريّ (وفق السياسة) + حالة العنصر عبر unified_decision.
    الاقتصاد مؤجَّل (economic_state=not_configured محجوز، لا مُختلق). نقيّ بلا قاعدة؛
    الإدامة في الغلاف async (crop_decision_endpoint) خلف علم تشغيليّ.
    """
    req, spatial_context = await _preview_spatial_context(req, user)
    st = await _compose_state(req, tenant_id=str(user.tenant_id) if user.tenant_id else None)
    kc_of = st["kc_of"]

    plan = plan_irrigation(
        [
            ForecastDay(et0_mm=d.et0_mm, kc=kc_of(d), rain_mm=d.rain_mm, runoff_mm=d.runoff_mm)
            for d in req.forecast
        ],
        taw_mm=st["taw_mm"],
        raw_fraction=st["raw_fraction"],
        policy=req.policy,
        initial_depletion_mm=req.management.initial_depletion_mm,
        max_application_mm=req.max_application_mm,
        season_budget_mm=req.season_budget_mm,
        water_price_per_m3=req.water_price_per_m3,
        yield_value_per_ha=req.yield_value_per_ha,
    )

    decision = unified_decision(st["twin"], plan.to_dict(), st["quality"], **spatial_context)
    did = ensure_decision_id(req.decision_id)
    decision["field_id"] = req.field_id
    decision["dynamic_kc"] = round(st["dyn_kc"], 3)
    decision["irrigation_plan"] = plan.to_dict()
    decision["decision_id"] = did
    decision["lineage"] = lineage_stage(did, "decision", field_id=req.field_id)
    return decision


@router.post("/api/v1/crop-twin/decision")
async def crop_decision_endpoint(
    req: CropDecisionRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يُصدر قرار المحصول الموحّد كـ**معاينة/سيناريو** فقط (لا يُدِيم قراراً آمِراً موازياً).

    DECISION-CENTER-UNIFY-01 (إغلاق الحوكمة، الشريحة 2): هذه النقطة معاينةٌ **دائمةٌ** — لا
    تكتب قراراً منصّيّاً آمِراً بعد الآن. المسار المحكوم وحده يملك القرارات الحقيقيّة:
    ``/decision-candidate`` → موافقة بشريّة/سياسة → decision-service (SoR). الحساب نقيّ
    (compose_crop_decision)؛ persisted=false وpreview_only=true دائماً — لا راية تُعيد باب
    الكتابة المباشرة الجانبيّ (أُزيلت راية CROP_TWIN_DIRECT_DECISION_ENABLED من هذه النقطة).
    """
    decision = await compose_crop_decision(req=req, user=user)
    # DECISION-CENTER-UNIFY-01: preview/scenario only — permanent. The platform does not
    # persist a parallel authoritative decision here; the governed candidate→approval path
    # (/decision-candidate → decision-service) owns real decisions.
    decision["persisted"] = False
    decision["preview_only"] = True
    return decision


class ProfitAwareDecisionRequest(CropDecisionRequest):
    """طلب القرار الواعي بالربح = طلب القرار + مدخلات اقتصاديّة + اختيار سياسة آليّ.

    auto_policy=True يدع الاقتصاد/السياق يختار السياسة (resolve_policy) بدل policy المُمرَّر.
    """

    auto_policy: bool = False
    water_source: str | None = None  # surface | shallow_well | deep_well | rain
    water_cost: str | None = None  # cheap | moderate | expensive
    energy_cost: str | None = None  # cheap | moderate | expensive
    region: str | None = None
    expected_yield_t_ha: float | None = None
    crop_price_per_t: float | None = None
    energy_kwh_ha: float | None = None
    energy_price_per_kwh: float | None = None
    fertilizer_price_per_kg: float | None = None
    irrigation_method: str | None = None  # flood|furrow|sprinkler|pivot|drip — يصحّح الماء الإجماليّ


async def compose_profit_aware_decision(
    req: ProfitAwareDecisionRequest,
    user: UserSchema = Depends(get_current_user),
):
    """القرار الموحّد الواعي بالربح: يملأ economic_state ويسمح للاقتصاد بتعديل السياسة.

    إن auto_policy=True ⇒ resolve_policy يختار السياسة من سياق التكلفة (بئر عميق/ماء
    غالٍ ⇒ profit_max...). يحسب economic_state من ماء الخطّة (م³/ها) والتسميد المتبقّي
    والأسعار المُمرَّرة. صدق: لا أسعار مُختلقة — الغائب يظهر missing_inputs/partial.
    """
    req, spatial_context = await _preview_spatial_context(req, user)
    st = await _compose_state(req, tenant_id=str(user.tenant_id) if user.tenant_id else None)
    kc_of = st["kc_of"]

    # ١) السياسة: آليّة من سياق التكلفة، أو المُمرَّرة.
    policy = req.policy
    policy_reasons: list[str] = []
    policy_auto = False
    if req.auto_policy:
        chosen, policy_reasons = resolve_policy(
            PolicyContext(
                region=req.region,
                crop=req.crop,
                water_source=req.water_source,
                water_cost=req.water_cost,
                energy_cost=req.energy_cost,
            )
        )
        policy = chosen.value
        policy_auto = True

    plan = plan_irrigation(
        [
            ForecastDay(et0_mm=d.et0_mm, kc=kc_of(d), rain_mm=d.rain_mm, runoff_mm=d.runoff_mm)
            for d in req.forecast
        ],
        taw_mm=st["taw_mm"],
        raw_fraction=st["raw_fraction"],
        policy=policy,
        initial_depletion_mm=req.management.initial_depletion_mm,
        max_application_mm=req.max_application_mm,
        season_budget_mm=req.season_budget_mm,
        water_price_per_m3=req.water_price_per_m3,
        yield_value_per_ha=req.yield_value_per_ha,
    )
    plan_dict = plan.to_dict()

    # ٢) economic_state من كمّيّات الخطّة + الأسعار المُمرَّرة (لا اختلاق).
    # التسميد: المتبقّي امتصاصُ عنصرٍ مُنمذَج (كجم N/ها)، لا كجم منتج سماد. لا تحويل
    # عنصر→منتج (نسبة الصنف/التركيز) ولا إمداد تربة هنا ⇒ لا يُسعَّر بسعر كجم المنتج؛
    # تكلفة السماد غير متاحة (مُعلَنة) بدل رقم مُضلِّل.
    # الماء الإجماليّ المسحوب = الصافي ÷ كفاءة التطبيق (Ea). طريقة مجهولة/غير ممرَّرة ⇒
    # كفاءة عامّة محافظة (0.70) — يبقى الصافي مصحَّحاً بـEa عامّة (مقبول وموسوم calibrated=false).
    gross_total_mm = gross_irrigation_mm(plan_dict["total_irrigation_mm"], req.irrigation_method)
    econ = economic_state(
        expected_yield_t_ha=req.expected_yield_t_ha,
        crop_price_per_t=req.crop_price_per_t,
        irrigation_m3_ha=gross_total_mm * 10.0,  # إجماليّ مسحوب (لا الصافي) ⇒ تكلفة ماء صادقة
        water_price_per_m3=req.water_price_per_m3,
        energy_kwh_ha=req.energy_kwh_ha,
        energy_price_per_kwh=req.energy_price_per_kwh,
        fertilizer_kg_ha=None,
        fertilizer_price_per_kg=req.fertilizer_price_per_kg,
    )
    econ["fertilizer_cost_status"] = "unavailable_no_nutrient_to_product_conversion"

    decision = unified_decision(
        st["twin"], plan_dict, st["quality"], economic=econ, **spatial_context
    )
    did = ensure_decision_id(req.decision_id)
    decision["field_id"] = req.field_id
    decision["dynamic_kc"] = round(st["dyn_kc"], 3)
    decision["irrigation_plan"] = plan_dict
    decision["irrigation_method"] = method_profile(req.irrigation_method)["method"]
    decision["gross_irrigation_mm"] = round(gross_total_mm, 2)
    decision["decision_id"] = did
    decision["lineage"] = lineage_stage(did, "decision", field_id=req.field_id)
    decision["policy_decision"] = {
        "resolved_policy": policy,  # ما اختاره الاقتصاد/السياق
        "applied_policy": plan_dict["policy"],  # ما طبّقته الخطّة فعلاً (قد يتراجع لنقص الأسعار)
        "auto": policy_auto,
        "reasons_ar": policy_reasons,
    }
    return decision


@router.post("/api/v1/crop-twin/decision/profit-aware")
async def profit_aware_decision_endpoint(
    req: ProfitAwareDecisionRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يُصدر القرار الواعي بالربح كـ**معاينة/سيناريو** فقط (لا يُدِيم قراراً آمِراً موازياً).

    DECISION-CENTER-UNIFY-01 (إغلاق الحوكمة، الشريحة 2): معاينةٌ **دائمةٌ** — الحساب نقيّ
    (compose_profit_aware_decision)؛ persisted=false وpreview_only=true دائماً. لا كتابة
    منصّيّة آمِرة موازية؛ المسار المحكوم (/decision-candidate → decision-service) وحده يملك
    القرارات (أُزيلت راية CROP_TWIN_DIRECT_DECISION_ENABLED من هذه النقطة).
    """
    decision = await compose_profit_aware_decision(req=req, user=user)
    # DECISION-CENTER-UNIFY-01: preview/scenario only — permanent, no parallel authoritative write.
    decision["persisted"] = False
    decision["preview_only"] = True
    return decision


async def _season_cultivar(user: UserSchema, season_id: str | None) -> str | None:
    """``seasons.cultivar`` under the caller's tenant; None when absent or unreadable — the
    AC-1 binding then names it missing, never fills it."""
    if not season_id:
        return None
    from api.persisted_canonical_repositories import load_season_cultivar
    from api.platform_runtime import tenant_connection

    try:
        async with tenant_connection(user) as conn:
            return await load_season_cultivar(conn, season_id=season_id)
    except Exception:  # noqa: BLE001 — unreadable is reported as missing downstream
        return None
