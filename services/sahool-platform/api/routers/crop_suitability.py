"""Crop screening and optional field-bound planting simulations for review only."""

from __future__ import annotations

from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Response
from starlette.concurrency import run_in_threadpool

from api.api_models import CropSuitabilityRequest
from api.crop_suitability import FieldConditions, rank_crops
from api.platform_runtime import get_current_user

router = APIRouter()


@router.post("/api/v1/crop-suitability")
async def crop_suitability(
    req: CropSuitabilityRequest,
    response: Response,
    user: UserSchema = Depends(get_current_user),
):
    """يرتّب المحاصيل بمعايير مرجّحة شفّافة (يحجب دون بيانات تربة حاكمة)."""
    if req.owner_scope is None:
        return await run_in_threadpool(_compare, req)
    if req.scenario is None or req.crops is not None or req.irrigated is None:
        raise HTTPException(422, "owner_requires_scenario_and_water_regime")

    import asyncpg

    from api.planting_field_evidence import apply_evidence, load_field_evidence, mark_owner_result

    response.headers["Cache-Control"] = "private, no-store"
    try:
        evidence = await load_field_evidence(req, user)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
        raise HTTPException(503, "planting_evidence_unavailable") from exc
    bound, holds, conflicts = apply_evidence(req, evidence)
    out = await run_in_threadpool(_compare, bound)
    return mark_owner_result(out, evidence, holds, conflicts, req.scenario.start_date)


def _compare(req: CropSuitabilityRequest):
    cond = FieldConditions(
        ph=req.ph,
        ec_dsm=req.ec_dsm,
        season_rain_mm=req.season_rain_mm,
        temp_mean_c=req.temp_mean_c,
        irrigated=req.irrigated,
    )
    try:
        if req.scenario is not None:
            from core.planting_choice import compare_planting

            from api.crop_introduction import _INTRO_TOLERANCE
            from api.crop_suitability import CROP_TOLERANCES
            from api.planting_calendar import check_planting_date

            if req.crops is not None:
                raise ValueError("choose_scenario_cases_or_crops")
            calendars = {
                c.crop: check_planting_date(c.crop, req.scenario.start_date.month)
                for c in req.scenario.cases
            }
            temperatures = {k: v["temp"] for k, v in _INTRO_TOLERANCE.items()}
            temperatures.update({t.crop: t.temp_range_c for t in CROP_TOLERANCES})
            result = compare_planting(req.scenario, cond, calendars, temperatures)
        else:
            result = rank_crops(cond, req.crops)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # F-SN-03: name the EC quantity the scores were computed from.
    return {**result, "ec_quantity": req.ec_quantity}
