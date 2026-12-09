"""Field-bound approved-sample 4R planning and the existing manual what-if contract."""

from __future__ import annotations

from core.agri_tools.tools.fertilizer import compute as compute_fertilizer
from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.districts.loader import resolve_stage_nutrient_demand
from core.season_phenology import resolve_crop_id
from fastapi import APIRouter, Depends, HTTPException

from api import lab_store
from api.api_models import Soil4RRequest
from api.nutrient_4r import SoilContext, approved_sample_4r_plan, full_4r_plan
from api.platform_runtime import (
    _assert_field_in_tenant,
    _db_unavailable,
    require_permission,
    tenant_connection,
)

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
                rows = await lab_store.latest_soil_4r_rows(
                    conn, tenant_id=str(user.tenant_id), field_id=field_id
                )
        except HTTPException:
            raise
        except Exception as exc:
            raise _db_unavailable("قراءة تحليل التربة", exc) from exc
        return approved_sample_4r_plan(field_id, rows)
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
        effective = inputs
        calibration = None
        if scenario.district is not None:
            district = scenario.district
            crop = resolve_crop_id(district.crop)
            if crop is None:
                raise HTTPException(422, "district_calibration_crop_unknown")
            calibration = resolve_stage_nutrient_demand(
                crop, district_id=district.district_id, variety=district.cultivar
            )
            if calibration["status"] != "resolved":
                raise HTTPException(422, detail=calibration)
            factor_name = {"N": "n_factor", "P2O5": "p_factor", "K2O": "k_factor"}[
                scenario.nutrient_basis
            ]
            factor = calibration["element_factors"][factor_name]
            effective = {**inputs, "uptake_kg_per_t": scenario.uptake_kg_per_t * factor}
            calibration = {**calibration, "seasonal_demand_factor": factor}
        try:
            estimate = compute_fertilizer(effective)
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
