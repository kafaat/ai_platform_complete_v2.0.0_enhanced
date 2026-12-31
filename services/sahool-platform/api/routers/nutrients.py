"""Field-bound approved-sample 4R planning and the existing manual what-if contract."""

from __future__ import annotations

from datetime import UTC, datetime

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api import lab_store
from api.api_models import Soil4RRequest
from api.nutrient_4r import (
    FertilizerDistrictUnavailable,
    SoilContext,
    approved_sample_4r_plan,
    evaluate_fertilizer_scenario,
    full_4r_plan,
)
from api.platform_runtime import (
    _assert_field_in_tenant,
    _db_unavailable,
    require_permission,
    tenant_connection,
)
from shared.farm_clock import farm_zone

router = APIRouter()


@router.post("/api/v1/nutrients/4r-plan")
async def nutrient_4r_plan(
    req: Soil4RRequest | None = None,
    user: UserSchema = Depends(require_permission(Permission.ACTIVITY_PLAN)),
    field_id: str | None = None,
):
    """خطة تسميد 4R للتربة الكلسيّة (تحجب ما يحتاج تحليلاً)."""
    if field_id is not None:
        if req is not None:
            raise HTTPException(422, "field_plan_requires_stored_inputs")
        try:
            async with tenant_connection(user) as conn:
                await _assert_field_in_tenant(conn, field_id)
                # Same stored farm clock as the extension observation. Older fields
                # without a usable zone retain this route's existing default policy.
                timezone = await conn.fetchval(
                    """SELECT a.timezone FROM fields f
                         JOIN farms a ON a.tenant_id=f.tenant_id AND a.farm_id=f.farm_id
                        WHERE f.tenant_id=$1::uuid AND f.field_id=$2""",
                    str(user.tenant_id),
                    field_id,
                )
                zone = farm_zone(timezone)
                eligibility = {"as_of": datetime.now(UTC).astimezone(zone).date()} if zone else {}
                rows = await lab_store.latest_soil_4r_rows(
                    conn, tenant_id=str(user.tenant_id), field_id=field_id, **eligibility
                )
        except HTTPException:
            raise
        except Exception as exc:
            raise _db_unavailable("قراءة تحليل التربة", exc) from exc
        return approved_sample_4r_plan(field_id, rows, **eligibility)
    if req is None:
        raise HTTPException(422, "field_id_or_manual_inputs_required")
    soil = SoilContext(
        caco3_pct=req.caco3_pct,
        ph=req.ph,
        p_ppm=req.p_ppm,
        p_method=req.p_method,
        fe_ppm=req.fe_ppm,
        zn_ppm=req.zn_ppm,
        om_pct=req.om_pct,
    )
    result = {"plan": full_4r_plan(soil, req.nutrients)}
    if req.fertilizer_scenario is not None:
        scenario = req.fertilizer_scenario
        inputs = scenario.model_dump(exclude_none=True)
        try:
            estimate, calibration = evaluate_fertilizer_scenario(inputs)
        except FertilizerDistrictUnavailable as exc:
            raise HTTPException(422, detail=exc.detail) from exc
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, "invalid_fertilizer_scenario") from exc
        result["fertilizer_scenario"] = {
            "status": "estimated",
            "inputs": inputs,
            "estimate": estimate,
            "source_ref_verified": False,
            "lab_supported": False,
            "execution_authorized": False,
            "local_compliance_evaluated": False,
        }
        if calibration is not None:
            result["fertilizer_scenario"]["district_calibration"] = calibration
    return result
