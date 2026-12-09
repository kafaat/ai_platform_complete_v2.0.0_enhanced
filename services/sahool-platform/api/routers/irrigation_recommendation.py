"""api/routers/irrigation_recommendation.py — توصية ريّ موحَّدة مشروطة بالملوحة (H5)
================================================================================
نقطة جديدة ``POST /api/v1/irrigation-recommendation`` تكشف سياسة
``api.irrigation_recommendation_policy.recommend_irrigation`` — تختار صيغة الريّ
بحسب توفّر فحص EC المخبريّ (Ks دائماً عند توفّره + غسل مشروط)، وتتدهور بصدق.

ET0 يُجلَب من **منتج محرّك الطقس** (``get_et0_product``) — المصدر الوحيد للمنصّة؛
تعذّره ⇒ 503 fail-closed (لا نواة ET0 محلّيّة، WS-C.1b Zero-Legacy).

**صدق:** مدخلات الملوحة (ECe/ECw/الصرف/الكفاءة) تُمرَّر صراحةً في الطلب — لا تُختلق.
إثراؤها من حالة الحقل (soil_lab_tests) متابعةٌ لاحقة موثَّقة. القيم تحتاج معايرة ميدانيّة.
"""

from __future__ import annotations

import functools
import logging

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from core.season_phenology import resolve_crop_id, stage_kc
from fastapi import APIRouter, Depends, HTTPException

from api.canonical_spectral_state import resolve_canonical_spectral_state
from api.canonical_water_stress import (
    SPECTRAL_MAX_AGE_DAYS,
    canonical_water_stress,
    water_stress_spectral_inputs,
)
from api.connection_lease import TenantConnectionLease

# مرحلةُ المرشَّح تُستورَد ولا تُكرَّر: سلسلةٌ ثانيةٌ باسم `"candidate"` هنا كانت ستُطابِق
# اليوم وتنحرف غداً، وشرطُ الإثبات يقارنها بما يُعيده المُسجِّل.
from api.crop_decision_bridge import CANDIDATE_STAGE
from api.decision_service_client import irrigation_candidate_lineage
from api.decision_service_client import submit_irrigation_candidate as _submit_candidate_to_decision
from api.field_context import _field_weather_context, active_season_row, field_irrigation_type
from api.field_context import field_elevation_or_none as _field_elevation_m
from api.irrigation_engineering_workspace import (
    build_manual_source,
    manual_canonical_location,
    manual_canonical_snapshot,
    validate_manual_weather_date,
)
from api.irrigation_models import (
    RAINFED_WATER_ASSESSMENT,
    FieldIrrigationRequest,
    IrrigationRecommendationRequest,
    declare_assumed_latitude,
    resolve_day_of_year,
    resolve_latitude,
)
from api.irrigation_recommendation_policy import (
    irrigation_candidate_confidence,
    irrigation_decision_provenance,
    recommend_irrigation,
)
from api.irrigation_state_guard import (
    LIMIT_NOT_DUE_UNPROVEN,
    apply_ledger_trigger_basis,
    assess_irrigation_state,
    fetch_latest_ledger_row,
    forecast_rain_bound_state,
    ledger_trigger_basis,
    persist_manual_specification,
    unavailable_candidate,
    unknown_applied_water_state,
    withhold_unproven_not_due,
)
from api.platform_runtime import get_current_user, require_permission, tenant_connection
from api.soil_enrichment import extract_texture, latest_lab_texture_row, soil_water_provenance
from api.soil_hydraulic_client import get_field_waterlogging
from api.soil_water import soil_water_params
from api.weather_advice import precipitation_incomplete_detail
from api.weather_service_client import (
    et0_provenance,
    et0_unavailable_field_response,
    et0_unavailable_http_exception,
    field_irrigation_weather_snapshot,
    get_weather_forecast,
    require_finite_et0_mm,
)
from api.weather_service_client import (
    get_irrigation_et0_product as _engine_et0,
)
from shared.agronomy.numeric_validation import NumericInputError

router = APIRouter()


_LOG = logging.getLogger("sahool.irrigation.et0")

# رموز حالة المحرّك المتعذّر ⇒ فشل مُغلَق (لا حساب ET0 محلّيّ بديل).
_ENGINE_DOWN_CODES = (502, 503, 504)


_field_weather_snapshot = functools.partial(
    field_irrigation_weather_snapshot, forecast_loader=get_weather_forecast
)


@router.post("/api/v1/irrigation-recommendation")
async def irrigation_recommendation(
    req: IrrigationRecommendationRequest,
    user: UserSchema = Depends(get_current_user),
):
    """توصية ريّ موحَّدة: صافٍ دائماً + إجهاد ملوحة عند توفّر EC + غسل مشروط.

    يُرجِع: ``net_irrigation_mm``/``salinity_leaching_mm``/``gross_irrigation_mm`` +
    ``policy`` (net_only/salinity_adjusted/salinity_with_leaching/blocked_for_review) +
    ``requires_expert_review`` + ``salinity_ks`` + ``evidence`` + ``rationale_ar``.

    ET0 من محرّك الطقس (المصدر الوحيد)؛ تعذّره ⇒ 503 صريح (لا حساب محلّيّ بديل).
    **والمطر إلزاميّ**: حذفُه ⇒ 503 بنفس شكل خطأ نقص المطر في بقيّة المنصّة، لا صفر.
    """
    # قبل ET0 عمداً: نقصُ المطر عطلُ **مُدخَلٍ** لا عطلُ اعتماديّة، فلا يُنفَق عليه نداءُ
    # شبكةٍ ولا يُبلَّغ برسالة «المحرّك غير متاح» — تشخيصٌ يسمّي غيرَ سببه يُطيل العطل.
    missing_rain = [
        index
        for index, value in enumerate((req.rain_recent_mm, req.forecast_rain_mm))
        if value is None
    ]
    if missing_rain:
        raise HTTPException(
            status_code=503,
            detail=precipitation_incomplete_detail(
                context="irrigation_recommendation", missing_intervals=missing_rain
            ),
        )

    # G15: يوم السنة المُرسَل أو تاريخ الخادم الفعليّ — لا ثابت 100 (مُعلَن المصدر).
    day_of_year, day_of_year_source = resolve_day_of_year(req.day_of_year)
    latitude, latitude_source = resolve_latitude(req.latitude_deg)
    try:
        et0_prod = await _engine_et0(
            t_min_c=req.t_min_c,
            t_max_c=req.t_max_c,
            solar_rad_mj_m2=req.solar_rad_mj_m2,
            rh_mean_pct=req.rh_mean_pct,
            wind_2m_ms=req.wind_2m_ms,
            day_of_year=day_of_year,
            latitude_deg=latitude,
            elevation_m=req.elevation_m,
            tenant_id=getattr(user, "tenant_id", None),
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503,
                detail="weather-engine ET0 unavailable — fail-closed (no local ET0 fallback)",
            ) from exc
        raise
    et0_mm = et0_prod.get("et0_mm")
    if et0_mm is None:
        # المحرّك رفض مُدخَلاً مستحيلاً (422) أو لم يُعِد ET0 (503) — لا float(None) ⇒ 500.
        raise et0_unavailable_http_exception(et0_prod)
    et0_mm = require_finite_et0_mm(et0_mm)
    try:
        recommendation = recommend_irrigation(
            et0_mm=et0_mm,
            crop=req.crop,
            stage=req.stage,
            rain_recent_mm=req.rain_recent_mm,
            forecast_rain_mm=req.forecast_rain_mm,
            **req.soil_moisture_inputs(),
            kc_override=req.kc_override,
            soil_ece=req.soil_ece,
            soil_ec_age_days=req.soil_ec_age_days,
            crop_salt_tolerance_ece=req.crop_salt_tolerance_ece,
            salt_slope_pct=req.salt_slope_pct,
            water_ec=req.water_ec,
            drainage=req.drainage,
            irrigation_efficiency=req.irrigation_efficiency,
            depletion_mm=req.depletion_mm,
            taw_mm=req.taw_mm,
            raw_fraction=req.raw_fraction,
            water_stress_class=req.water_stress_class,
            policy=req.policy,
            water_price_per_m3=req.water_price_per_m3,
            yield_value_per_ha=req.yield_value_per_ha,
        )
    except NumericInputError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_irrigation_numeric_input", "message": str(exc)},
        ) from exc
    return {
        **recommendation,
        "et0": {
            **declare_assumed_latitude(et0_provenance(et0_prod), latitude_source),
            "day_of_year": day_of_year,
            "day_of_year_source": day_of_year_source,
        },
    }


@router.post("/api/v1/fields/{field_id}/irrigation-recommendation")
async def field_irrigation_recommendation(
    field_id: str,
    req: FieldIrrigationRequest,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """توصية ريّ مُثراة تلقائيّاً من حالة الحقل (WS-D.2) — **مرشَّح** لخدمة القرار.

    يقرأ آليّاً (لا يطلب من العميل): استنزاف منطقة الجذور Dr + ثقته من ``water_ledger``،
    وTAW من ``soil_water_params`` (مع إعلان مصدره)، والمحصول/المرحلة من الموسم النشط،
    والإجهاد المائيّ الكنسيّ. **صدق:** مفقود ≠ صفر · ``0 ≤ Dr ≤ TAW`` وإلّا
    ``inconsistent_state`` بلا قصّ · دفتر قديم ⇒ قيد مُعلَن · TAW غير المُعايَر مُعلَن.

    **حدود الملكيّة:** هذه توصية **مرشَّحة** (candidate) — لا تُنشئ مهمّة؛ التنفيذ عبر
    خدمة القرار (موافقة/سياسة). ET0 من طقس الطلب (FAO-56)؛ الاستنزاف يقود قرار الإطلاق.
    """
    from datetime import UTC, date, datetime

    from api.calibration_ingest import irrigation_calibration_scope, resolve_irrigation_calibration

    canonical = None
    calibration = None
    if req.manual_execution:
        if not has_permission(user, Permission.IRRIGATION_MANAGE):
            raise HTTPException(
                status_code=403, detail="manual irrigation specification requires irrigation manage"
            )
        if req.has_manual_evidence_overrides():
            raise HTTPException(
                status_code=422, detail="manual execution needs server water and weather evidence"
            )

    async with TenantConnectionLease(lambda: tenant_connection(user)) as conn:
        # سياق الحقل + الموسم النشط (يرفع 404 إن غاب الحقل).
        field_lat, field_lon, crop, stage, days_since_sowing = await _field_weather_context(
            conn, field_id
        )
        season = await active_season_row(conn, field_id)
        season_id = season["season_id"] if season else None
        irrigation_type = await field_irrigation_type(conn, field_id, season)
        rainfed = irrigation_type == "rainfed"
        if rainfed and req.manual_execution:
            raise HTTPException(409, detail="rainfed_supplemental_capability_unverified")
        if req.manual_execution:
            from api.canonical_water_state import (
                MAX_LEDGER_AGE_HOURS,
                CanonicalWaterState,
                resolve_canonical_water_state,
            )

            resolved = await resolve_canonical_water_state(
                conn, tenant_id=str(user.tenant_id), field_id=field_id
            )
            if not isinstance(resolved, CanonicalWaterState) or not resolved.operational_eligible:
                raise HTTPException(
                    status_code=409, detail="manual_canonical_water_not_operational"
                )
            # PERF-09: the connection was returned to the pool while weather-service answered.
            # The season read before that wait must still be the active one.
            current = await active_season_row(conn, field_id)
            if (current["season_id"] if current else None) != season_id:
                raise HTTPException(409, detail="manual_season_changed_during_evaluation")
            try:
                canonical = manual_canonical_snapshot(
                    resolved.to_dict(),
                    str(season_id),
                    req.manual_execution.season_id,
                    MAX_LEDGER_AGE_HOURS,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        # أحدث استنزاف + عمره (نضارة) — مفقود يبقى None (لا صفر مُختلَق).
        lrow = await fetch_latest_ledger_row(conn, field_id)
        # UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01: علَمُ القيد يوميٌّ لا يرث —
        # يومٌ مُسجَّلٌ فوق أيّامٍ بلا سجلّ استنزافُه الموروث مبنيٌّ على ريٍّ مجهول. فحين يقول
        # أحدثُ قيدٍ «مُسجَّل» تُمشى السلسلةُ إلى مرساتها (لا يُقرأ يومُه وحدَه).
        from api.water_ledger_auto import (
            applied_water_limitation_notes,
            depletion_is_upper_bound,
            irrigation_known,
            resolve_applied_water_status,
            resolve_forecast_rain_in_chain,
        )

        applied_status = await resolve_applied_water_status(conn, field_id, lrow)
        forecast_rain = await resolve_forecast_rain_in_chain(conn, field_id) if lrow else None
        soil_row = await latest_lab_texture_row(conn, field_id)  # WS-D.2b: نسيج مخبريّ ⇒ TAW
        field_elevation = await _field_elevation_m(conn, field_id)
        basis = ledger_trigger_basis(dict(lrow) if lrow else None, req.root_depth_m)
        tenant_id = getattr(user, "tenant_id", None)
        if tenant_id and canonical is None and basis is None and lrow is not None and not rainfed:
            scope = await irrigation_calibration_scope(
                conn, str(tenant_id), field_id, season, crop, stage
            )
            calibration = await resolve_irrigation_calibration(
                conn, str(tenant_id), scope, now=datetime.now(UTC)
            )

    depletion_mm = lrow["depletion_mm"] if lrow else None
    dep_conf = lrow["confidence"] if lrow else None
    ledger_date = lrow["ledger_date"] if lrow else None
    ledger_age_hours = (
        float(lrow["age_hours"]) if (lrow and lrow["age_hours"] is not None) else None
    )
    # UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01: ثقةُ القيد المنخفضة لا تقول
    # **لماذا**. قيدٌ آليٌّ بلا صفِّ ريّ استنزافُه حدٌّ أعلى (الريُّ قُرِئ صفراً لأنّه
    # مجهول) — يُسمّى في المخرَج ولا يُخصَم مرّةً ثانية من الثقة (القيدُ خصمه أصلاً).
    applied_water_limitations = applied_water_limitation_notes(applied_status)

    # WS-D.2b: نسيج مخبريّ حقيقيّ ⇒ TAW أدقّ + نَسَب مصدر صريح + خفض ثقة عند fallback.
    texture_lab = extract_texture(soil_row["result"]) if soil_row else None
    texture_sampled_on = str(soil_row["sampled_on"]) if soil_row else None
    texture_age_days = (
        float(soil_row["age_days"]) if (soil_row and soil_row["age_days"] is not None) else None
    )
    sw = soil_water_params(texture=texture_lab, root_depth_m=req.root_depth_m)
    taw_mm = sw["taw_mm"]
    soil_prov = soil_water_provenance(
        texture_known=bool(sw.get("texture_known")),
        texture_value=sw.get("texture"),
        texture_sampled_on=texture_sampled_on,
        texture_age_days=texture_age_days,
        root_depth_supplied=req.root_depth_m is not None and req.root_depth_m > 0,
        evidence_ref=soil_row["evidence_ref"] if soil_row else None,
    )
    taw_source = soil_prov["taw"]["source"]
    if calibration is not None:
        sw["raw_fraction"] = calibration["raw_fraction"]
    if canonical is None and basis is not None:  # trigger on the ledger's own TAW/RAW
        taw_mm, taw_source, sw, soil_prov = apply_ledger_trigger_basis(basis, sw, soil_prov)
    if canonical is not None:
        # The manual target uses one server-owned root-zone/water state, not a client fallback.
        if (
            applied_status != "recorded"
            or depletion_mm is None
            or float(depletion_mm) != canonical["depletion_mm"]
            or str(ledger_date) != canonical["ledger_date"]
        ):
            raise HTTPException(status_code=409, detail="manual_water_changed_or_applied_unknown")
        depletion_mm = canonical["depletion_mm"]
        dep_conf = canonical["depletion_confidence"]
        ledger_age_hours = canonical["ledger_age_hours"]
        taw_mm = canonical["taw_mm"]
        sw = {**sw, "raw_fraction": canonical["raw_fraction"]}
        taw_source = "canonical_root_zone_profile"
        crop = canonical["crop"]
        stage = canonical["growth_stage"]
        soil_prov = {
            **soil_prov,
            "confidence_penalty": 0.0,
            "taw": {"source": taw_source},
            "canonical_evidence": canonical["evidence"],
        }

    # شرطُ الإغلاق (أ): ريٌّ مجهولٌ في السلسلة ⇒ الاستنزافُ **حدٌّ أعلى** لا قياس، فلا يُقدَّم
    # استنزافاً ولا تُبنى عليه كمّيّةُ ريّ (الاتّجاهُ معروف: إفراطٌ في الريّ). غيابٌ مُعلَن:
    # ``insufficient_data`` والحدُّ الأعلى باسمه. (المسارُ اليدويّ يرفض قبل هذا بـ409.)
    depletion_upper_bound_mm = None
    if canonical is None and depletion_is_upper_bound(applied_status, depletion_mm):
        state, depletion_upper_bound_mm = unknown_applied_water_state(
            depletion_mm, forecast_rain, applied_water_limitations, taw_source
        )
        depletion_mm = None
    else:
        state = assess_irrigation_state(
            depletion_mm=depletion_mm,
            taw_mm=taw_mm,
            ledger_age_hours=ledger_age_hours,
            taw_source=taw_source,
        )
        state = forecast_rain_bound_state(state, forecast_rain)  # named; verdict judged below
    if stage is None:
        state = {
            **state,
            "available": False,
            "status": "insufficient_data" if state["available"] else state["status"],
            "limitations": [*state["limitations"], "growth_stage_unavailable"],
        }

    inputs = {
        "depletion_mm": round(float(depletion_mm), 2) if depletion_mm is not None else None,
        "taw_mm": taw_mm,
        "raw_fraction": sw["raw_fraction"],
        "depletion_fraction": state["depletion_fraction"],
        "taw_source": taw_source,
        "soil_provenance": soil_prov,
        "ledger_age_hours": round(ledger_age_hours, 1) if ledger_age_hours is not None else None,
        # None = القيدُ لم يُعلِن (يدويّ/قديم) — لا يُفترَض «مُسجَّلاً».
        "applied_water_status": applied_status,
        "irrigation_known": irrigation_known(applied_status),
        # الريُّ مجهول ⇒ ``depletion_mm=None`` وهذا الحدُّ الأعلى باسمه (لا يُقرأ استنزافاً).
        "depletion_upper_bound_mm": depletion_upper_bound_mm,
        # True ⇔ the depletion credits unconfirmed forecast rain (drier than shown if it did not fall)
        "depletion_is_lower_bound": forecast_rain is not None and depletion_mm is not None,
        "forecast_rain_in_chain": forecast_rain,
        "crop": crop,
        "stage": stage,
    }
    evidence_ids = [f"field-context:{field_id}", f"soil-water-params:{taw_source}"]
    if calibration is not None:
        inputs["raw_calibration"] = calibration
        evidence_ids.append(f"irrigation-raw-calibration:{calibration['version']}")
    if soil_prov["texture"]["source"] == "lab_measured" and texture_sampled_on is not None:
        evidence_ids.append(f"soil-lab-texture:{soil_row['evidence_ref']}")
    if ledger_date is not None:
        evidence_ids.append(f"water-ledger:{field_id}:{ledger_date}")

    # fail-closed: حالة غير متّسقة/ناقصة ⇒ لا توصية (لا قصّ، لا افتراض صفر).
    if not state["available"]:
        return unavailable_candidate(
            state["status"], field_id, season_id, inputs, evidence_ids, state["limitations"]
        )

    # الإجهاد المائيّ الكنسيّ (للطبقة/الإلحاح) — best-effort، لا يحجب. WS-D.3: يُمرَّر
    # التأكيد الطيفيّ (NDMI+MSI + تاريخاهما) فيصل MSI فعلاً إلى المرشَّح؛ التوافق الزمنيّ
    # وغياب أحد الدليلين يُقرّران التصعيد داخل canonical_water_stress (لا هنا).
    spectral_product = None
    try:
        spectral_product = await resolve_canonical_spectral_state(
            field_id=field_id, tenant_id=str(user.tenant_id)
        )
    except Exception:  # noqa: BLE001 -- missing QA is not a physical-water failure
        _LOG.warning("Spectral product unavailable for field %s", field_id)
    stress = canonical_water_stress(
        {
            "depletion_mm": depletion_mm,
            "taw_mm": taw_mm,
            "raw_fraction": sw["raw_fraction"],
            "depletion_confidence": dep_conf,
            **water_stress_spectral_inputs(spectral_product),
        },
        as_of=date.today(),
        max_spectral_age_days=SPECTRAL_MAX_AGE_DAYS,
    )
    water_stress_class = stress["water_stress_class"] if stress else None
    # WS-D.3: نَسَب التأكيد الطيفيّ في الأدلّة (يُثبِت أنّ MSI وصل المرشَّح).
    if stress and stress.get("spectral_confirmation_available"):
        evidence_ids.extend(stress.get("spectral_evidence_ids", []))
        evidence_ids.append(
            f"spectral-confirmation:ndmi+msi:{'detected' if stress.get('spectral_stress_detected') else 'no-stress'}"
        )

    # fields-16: ارتفاع الحقل المسجَّل لا 2000م ثابتة؛ مجهولٌ ⇒ None فيُعلِن المحرّك degraded.
    elevation_m = field_elevation
    if canonical is not None:
        try:
            field_lat, field_lon, elevation_m = manual_canonical_location(canonical)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    if elevation_m is None:
        state["limitations"] = [
            *state["limitations"],
            "field elevation unknown — ET0 is computed without it and declared degraded",
        ]

    # WS-D.2c: الطقس يُجلَب آليّاً من محرّك الطقس (المسار الأساسيّ). حرارة الطلب تجاوز
    # يدويّ فقط. تعذّر جلب الطقس ⇒ dependency_unavailable (لا توصية على طقس مفقود).
    manual_wx = req.manual_weather_override()
    weather_limitation: str | None = None
    try:
        if manual_wx is not None:
            wx = manual_wx
            weather_limitation = "manual weather override (not auto-fetched from weather-engine)"
        else:
            wx = await _field_weather_snapshot(field_lat, field_lon)
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            return {
                "status": "dependency_unavailable",
                "field_id": field_id,
                "season_id": season_id,
                "inputs": inputs,
                "recommendation": None,
                "ownership": "recommendation_candidate → decision-service",
                "confidence": None,
                "evidence_ids": evidence_ids,
                "limitations": [
                    *state["limitations"],
                    "weather-engine forecast unavailable — fail-closed (no recommendation)",
                ],
                "calibrated": False,
            }
        raise

    # طقس ناقص (لا حرارة) ⇒ لا توصية (لا اختلاق).
    if wx.get("t_min_c") is None or wx.get("t_max_c") is None:
        return {
            "status": "dependency_unavailable",
            "field_id": field_id,
            "season_id": season_id,
            "inputs": inputs,
            "recommendation": None,
            "ownership": "recommendation_candidate → decision-service",
            "confidence": None,
            "evidence_ids": evidence_ids,
            "limitations": [*state["limitations"], "weather snapshot missing temperature"],
            "calibrated": False,
        }

    # ومطرٌ ناقصٌ يقف حيث تقف الحرارة. كان هذا المسارُ **لا يمرّر المطرَ أصلاً**، فتأخذه
    # النواةُ صفراً — والصفرُ يُنقِص المطروحَ من الحاجة فيرفع الكمّيّة: انحيازٌ في اتّجاه
    # الإذن بالريّ، صامتٌ في المخرَج. وتوثيقُ هذه الدالّة يقول «**صدق:** مفقود ≠ صفر» —
    # وكان صادقاً عن الاستنزاف والتربة، ساكتاً عن المطر.
    if wx.get("rain_recent_mm") is None or wx.get("forecast_rain_mm") is None:
        return {
            "status": "dependency_unavailable",
            "field_id": field_id,
            "season_id": season_id,
            "inputs": inputs,
            "recommendation": None,
            "ownership": "recommendation_candidate → decision-service",
            "confidence": None,
            "evidence_ids": evidence_ids,
            "limitations": [
                *state["limitations"],
                precipitation_incomplete_detail(
                    context="field_irrigation_recommendation",
                    missing_intervals=[
                        i
                        for i, key in enumerate(("rain_recent_mm", "forecast_rain_mm"))
                        if wx.get(key) is None
                    ],
                )["message_ar"],
            ],
            "calibrated": False,
        }

    # Manual source uses canonical elevation and a current dated server forecast.
    if canonical is not None:
        try:
            validate_manual_weather_date(wx, date.today())
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # G15: يوم المحرّك/التجاوز، وإلّا تاريخ الخادم الفعليّ — لا ثابت 100 (مُعلَن المصدر).
    wx_doy, wx_doy_source = resolve_day_of_year(wx.get("day_of_year"))
    # ET0 from the weather engine at the field's elevation (manual: canonical elevation).
    try:
        et0_prod = await _engine_et0(
            t_min_c=wx["t_min_c"],
            t_max_c=wx["t_max_c"],
            solar_rad_mj_m2=wx.get("solar_rad_mj_m2"),
            rh_mean_pct=wx.get("rh_mean_pct"),
            wind_2m_ms=wx.get("wind_2m_ms"),
            day_of_year=wx_doy,
            latitude_deg=field_lat,
            elevation_m=elevation_m,
            valid_time=wx.get("valid_time"),
            tenant_id=getattr(user, "tenant_id", None),
        )
    except HTTPException as exc:
        # فشل مُغلَق: تعذّر المحرّك ⇒ لا حساب ET0 محلّيّ بديل (dependency_unavailable).
        if exc.status_code in _ENGINE_DOWN_CODES:
            return {
                "status": "dependency_unavailable",
                "field_id": field_id,
                "season_id": season_id,
                "inputs": inputs,
                "recommendation": None,
                "ownership": "recommendation_candidate → decision-service",
                "confidence": None,
                "evidence_ids": evidence_ids,
                "limitations": [
                    *state["limitations"],
                    "weather-engine ET0 unavailable — fail-closed (no local ET0 fallback)",
                ],
                "calibrated": False,
            }
        raise

    et0_mm = et0_prod.get("et0_mm")
    if et0_mm is None:
        # طقس الحقل نفسه رُفض أو نقص: فشل مُغلَق بأسباب المحرّك بدل float(None) ⇒ 500.
        return et0_unavailable_field_response(
            et0_prod, field_id, season_id, inputs, evidence_ids, state["limitations"]
        )
    evidence_ids.append(f"weather-engine-et0:{et0_prod.get('weather_snapshot_id')}")

    et0_mm = require_finite_et0_mm(et0_mm)
    try:
        rec = recommend_irrigation(
            et0_mm=et0_mm,
            crop=crop,
            stage=stage,
            # G1: Kc اليوميّ (FAO-56) من عمر المحصول — لا قيمة المرحلة الواحدة لكامل المرحلة.
            kc_override=stage_kc(resolve_crop_id(crop), days_since_sowing),
            rain_recent_mm=wx["rain_recent_mm"],
            forecast_rain_mm=wx["forecast_rain_mm"],
            depletion_mm=depletion_mm,
            taw_mm=taw_mm,
            raw_fraction=sw["raw_fraction"],
            water_stress_class=water_stress_class,
            policy=req.policy,
            water_price_per_m3=req.water_price_per_m3,
            yield_value_per_ha=req.yield_value_per_ha,
            waterlogging=await get_field_waterlogging(getattr(user, "tenant_id", None), field_id),
        )
    except NumericInputError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "invalid_irrigation_numeric_input",
                "source": "field_data",
                "message": str(exc),
            },
        ) from exc

    if withhold_unproven_not_due(rec, forecast_rain):  # same policy trigger as the verdict
        limits = [*state["limitations"], LIMIT_NOT_DUE_UNPROVEN]
        return unavailable_candidate(
            "insufficient_data", field_id, season_id, inputs, evidence_ids, limits
        )
    rec.update(RAINFED_WATER_ASSESSMENT if rainfed else {})
    # ثقة: تبدأ من ثقة الاستنزاف المخزَّنة، وتُخفَّض بكلّ قيد مُعلَن (حالة + تربة)
    # وبعقوبة نَسَب التربة (fallback عامّ) — شفّاف، غير معايَر (WS-D.2b).
    confidence = irrigation_candidate_confidence(
        dep_conf, state["limitations"], soil_prov["confidence_penalty"]
    )

    # WS-D.2d: المرشَّح ليس قراراً. approval_state يمنع عرض «اروِ» كقرار نهائيّ قبل
    # الاعتماد. التقديم صريح فقط (submit_to_decision) — لا تلقائيّ (حوكمة الموافقة).
    approval_state = "not_submitted"
    decision_id = None
    submit_limitation: str | None = None
    ac1 = None  # AC-1/AC-6 lineage (EX-WATER-01 path B); set only when submission is attempted
    if req.submit_to_decision and rainfed:
        approval_state = "blocked_rainfed_capability_unverified"
        submit_limitation = "rainfed_supplemental_capability_unverified"
    elif req.submit_to_decision and (
        et0_prod.get("method") != "fao56_penman_monteith"
        or et0_prod.get("quality_status") != "validated"
    ):
        # Input acceptance is not regional calibration. Keep fallback/degraded ET0
        # visible as advisory, but do not persist an execution specification or
        # submit it into the governed decision chain.
        approval_state = "blocked_et0_advisory_only"
        submit_limitation = (
            "et0_advisory_only — لم يُقدَّم: ET0 تقديري أو غير مكتمل الجودة؛ "
            "قبول مدخلات Penman–Monteith لا يثبت معايرة محلية."
        )
    elif req.submit_to_decision and rec["forecast_hold"] and rec["should_irrigate"] is None:
        # حجزُ المطر يمنع التقديم. المرشَّحُ الذي لا قرارَ فيه (`should_irrigate=None`)
        # ليس شيئاً يُعتمَد؛ وتقديمُه كان سيُنتِج سجلَّ موافقةٍ على امتناع.
        approval_state = "blocked_forecast_rain_hold"
        submit_limitation = (
            "forecast_rain_hold_requires_reassessment — لم يُقدَّم: مطرٌ متوقَّعٌ يؤجّل الريّ "
            "بينما بلغ الاستنزافُ عتبةَ الإطلاق. أعِد التقييم بعد المطر."
        )
    elif req.submit_to_decision and (
        rec["should_irrigate"] is not True or rec.get("requires_expert_review")
    ):
        # IRRIGATION-CANDIDATE-HAS-NO-LINEAGE-01: مرشّحٌ لا يوصي بالريّ، أو يشترط خبيراً (ملوحةٌ حرجة)،
        # ليس شيئاً يعتمده المراجِع العامّ — كان يُقدَّم ويُعتمَد لأنّ المرشّح لا يحمل هذين الحقلين.
        approval_state = (
            "blocked_requires_expert_review"
            if rec.get("requires_expert_review")
            else "blocked_not_recommending_irrigation"
        )
        submit_limitation = (
            "لم يُقدَّم: المرشّح يشترط مراجعةَ خبير (ملوحة حرجة)"
            if rec.get("requires_expert_review")
            else "لم يُقدَّم: التوصية لا تقترح ريّاً — لا شيء يُعتمَد"
        )
    elif (
        req.submit_to_decision
        and (
            ac1 := await irrigation_candidate_lineage(
                user, field_id, season, inputs, wx, et0_prod, ledger_date, days_since_sowing
            )
        ).blocked
    ):
        approval_state, submit_limitation = ac1.blocked_state()
    elif req.submit_to_decision:
        # **عقدُ التسجيل هو عقدُ `crop_decision_bridge` نفسُه.** كان هذا المسار يرسل
        # `recommendation` و`status` — حقلين لا يقرؤهما المُسجِّل — فتُحفَظ قيمةٌ فارغة،
        # ثمّ يُستنتَج `pending_approval` **محلّيّاً** من غياب استثناء. أي إعلانُ نجاحٍ
        # بلا شاهدٍ عليه، في مسارٍ يقود إلى ماءٍ يُصرَف.
        from api.irrigation_recommendation_policy import (
            irrigation_candidate_record,
            seal_irrigation_candidate,
        )

        candidate = irrigation_candidate_record(
            rec,
            field_id=field_id,
            season_id=season_id,
            confidence=confidence,
            evidence_ids=evidence_ids,
            et0_snapshot_id=et0_prod.get("weather_snapshot_id"),
            et0_product=et0_provenance(et0_prod),
            weather_valid_time=wx.get("valid_time"),
            taw_source=taw_source,
            applied_status=applied_status,
        )
        if calibration is not None:
            candidate["provenance"]["raw_calibration"] = calibration
        if req.manual_execution:
            try:
                source = build_manual_source(
                    intent=req.manual_execution,
                    tenant_id=str(user.tenant_id),
                    field_id=field_id,
                    season_id=str(season_id),
                    canonical=canonical,
                    applied_status=applied_status,
                    recommendation=rec,
                    weather=wx,
                    et0=et0_prod,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            # Persist the declared specification before submission. It is not an approval;
            # decision-service reviews the exact source, including declaration provenance.
            async with tenant_connection(user) as conn:
                await persist_manual_specification(conn, source, str(user.user_id))
            candidate["manual_execution_source"] = source
        # IRRIGATION-CANDIDATE-HAS-NO-LINEAGE-01: بلا `candidate_lineage_id` كان الاعتمادُ يفشل دائماً
        # (`candidate_lineage_mismatch` — NULL لا يساوي شيئاً). النَّسَبُ بصمةُ المحتوى نفسِه (نمطُ MPC)،
        # والمعرّفُ حتميٌّ منه، فإعادةُ التقديم بالمحتوى نفسِه إعادةٌ لا مرشّحٌ ثانٍ.
        tenant_key = str(getattr(user, "tenant_id", "") or "")
        record_payload = {
            "decision_id": seal_irrigation_candidate(
                candidate, tenant_key=tenant_key, field_id=field_id
            ),
            "field_id": field_id,
            "season_id": season_id,
            "decision_type": "irrigation",
            "stage": CANDIDATE_STAGE,
            "decision_value": candidate,
            "created_by": getattr(user, "username", None) or getattr(user, "user_id", None),
            "provenance": irrigation_decision_provenance(rec, evidence_refs=evidence_ids),
            **ac1.record_fields,
        }
        try:
            res = await _submit_candidate_to_decision(
                record_payload, getattr(user, "tenant_id", None)
            )
            decision_id = res.get("decision_id") or res.get("id")
            # شاهدُ الحفظ لا غيابُ الاستثناء: نقطةُ التسجيل لا تُعيد `status`، فاستنتاجُ
            # `pending_approval` منها محلّيّاً كان يُعلِن نجاحاً لم يُثبَت.
            proven = (
                res.get("authoritative") is True
                and res.get("persisted") is True
                and decision_id == record_payload["decision_id"]
                and res.get("tenant_id") == tenant_key
                and res.get("stage") == CANDIDATE_STAGE
            )
            if proven:
                approval_state = "pending_approval"
            else:
                decision_id = None
                approval_state = "submit_unproven"
                submit_limitation = (
                    "decision-service did not confirm authoritative persistence of the "
                    "pending_approval candidate — fail-closed (not submitted)"
                )
        except HTTPException as exc:
            # فشل مُغلَق: تعذّر خدمة القرار ⇒ لم يُقدَّم (لا اختلاق تقديم ناجح).
            if exc.status_code in _ENGINE_DOWN_CODES:
                approval_state = "submit_unavailable"
                submit_limitation = "decision-service unavailable — candidate not submitted"
            elif (refused := ac1.refusal(exc.status_code, exc.detail)) is not None:
                approval_state, submit_limitation = refused
            else:
                raise

    return {
        "status": "recommendation_ready",
        "field_id": field_id,
        "season_id": season_id,
        "irrigation_type": irrigation_type,  # season's, else field's; None = unknown
        "generated_on": date.today().isoformat(),
        "inputs": inputs,
        "recommendation": {
            "should_irrigate": rec["should_irrigate"],
            "trigger_reason": rec["trigger_reason"],
            "net_irrigation_mm": rec["net_irrigation_mm"],
            "advisory_range_mm": rec.get("advisory_range_mm"),  # محصول مجهول ⇒ نطاق لا عمق
            "target_refill_mm": rec["target_refill_mm"],
            "water_stress_class": water_stress_class,
            "urgency": rec["urgency"],
            # `timing_ar`/`rationale_ar` هما الموضعان الوحيدان اللذان يذكران المطرَ
            # المتوقَّع للمزارع. حجبُهما كان يجعل الحجزَ صامتاً: قرارٌ يُمتنَع عنه بلا سبب.
            "timing_ar": rec["timing_ar"],
            "rationale_ar": rec["rationale_ar"],
            "forecast_hold": rec["forecast_hold"],
            "policy_knobs": rec["policy_knobs"],
        },
        "et0": et0_provenance(et0_prod),
        "weather": {
            "source": wx["source"],
            "valid_time": wx.get("valid_time"),
            "day_of_year": wx_doy,
            "day_of_year_source": wx_doy_source,
            "rain_recent_source": wx.get("rain_recent_source"),
        },
        # WS-D.3: تأكيد طيفيّ (NDMI+MSI) — يُثبِت أنّ MSI وصل المرشَّح؛ غياب أحد الدليلين
        # أو تباعد تاريخيهما ⇒ available=False و detected=None (لا تصعيد مُختلَق).
        "spectral_confirmation": {
            "available": bool(stress and stress.get("spectral_confirmation_available")),
            "stress_detected": stress.get("spectral_stress_detected") if stress else None,
            "confidence": stress.get("spectral_confidence") if stress else None,
            "escalation_eligible": bool(stress and stress.get("escalation_eligible")),
        },
        "ownership": "recommendation_candidate → decision-service",
        # WS-D.2d: حالة الاعتماد صريحة — «اروِ» ليس قراراً نهائيّاً قبل approved.
        "approval_state": approval_state,
        "decision_id": decision_id,
        "agronomic_context": ac1.report() if ac1 else None,
        "confidence": confidence,
        "evidence_ids": evidence_ids,
        "limitations": [
            *state["limitations"],
            *soil_prov["limitations"],
            *rec.get("limitations", []),
            *applied_water_limitations,
            *([weather_limitation] if weather_limitation else []),
            *([submit_limitation] if submit_limitation else []),
        ],
        "calibrated": False,
    }
