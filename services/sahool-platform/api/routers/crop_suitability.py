"""Crop screening and optional field-bound planting simulations for review only."""

from __future__ import annotations

import math
from datetime import UTC, datetime

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from core.season_phenology import crop_kc_profile
from fastapi import APIRouter, Depends, HTTPException, Response
from starlette.concurrency import run_in_threadpool

from api import lab_store, platform_runtime
from api.api_models import CropSuitabilityRequest
from api.crop_suitability import FieldConditions, rank_crops
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.field_context import normalize_irrigation_type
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
            from core.variety_suitability import compare_planting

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


# ── Authenticated, read-only field inputs for a hypothetical planting comparison ──

_ASSAYS = ("ecw_ds_m", "sar", "boron_mg_l", "chloride_mg_l")


async def read_water(conn, field_id: str, now: datetime) -> dict:
    """Keep the per-source verdict even when a blend appears safe."""
    from api.irrigation_runtime_orchestrator import _current_salinity_proof

    proof = await _current_salinity_proof(
        conn, field_id=field_id, now=now, raise_on_read_error=True, round_for_display=False
    )
    if not proof:
        return {"status": "UNKNOWN", "values": dict.fromkeys(_ASSAYS), "samples": []}
    samples = proof.get("source_verdicts", [])
    blend = proof.get("blend_water_quality", {})
    values = {
        "ecw_ds_m": blend.get("ec_ds_m", {}).get("value"),
        "sar": blend.get("sar", {}).get("value"),
        "boron_mg_l": blend.get("boron_mg_l"),
        "chloride_mg_l": blend.get("chloride_mg_l"),
    }
    status = "AVAILABLE"
    if any(s["status"] != "clear" for s in samples):
        status = "BLOCKED"
    elif (
        not samples
        or any(not s["water_quality_sample_id"] or not s["sampled_at"] for s in samples)
        or any(v is None or not math.isfinite(v) or v < 0 for v in values.values())
    ):
        status = "UNKNOWN"
    return {"status": status, "values": values, "samples": samples}


def _surface(lab: dict) -> dict:
    item = lab.get("ece") or {}
    basis = lab["surface_status"]
    status = "UNKNOWN"
    if basis == "conflicting":
        status = "CONFLICT"
    elif lab.get("critical_ece"):
        # An unresolved critical layer calls for review, even below the surface.
        item = lab["critical_ece"]
        basis = "critical_layer"
        status = "BLOCKED"
    elif basis == "complete":
        if item.get("zone_id"):
            basis = "zone_only"
        elif not item.get("result_id") or item.get("sampled_on_source") != "sampled_on":
            basis = "missing_sample_or_date"
        elif item.get("value") is not None:
            status = "AVAILABLE"
    return {
        "status": status,
        "basis": basis,
        "value": item["value"] if status == "AVAILABLE" else None,
        **{
            k: item.get(k)
            for k in ("result_id", "test_id", "sampled_on", "depth_from_cm", "depth_to_cm")
        },
    }


def _permitted(req, user) -> list[Permission]:
    permissions = [Permission.FIELD_VIEW]
    if req.irrigated:
        permissions.append(Permission.IRRIGATION_VIEW)
    if not all(has_permission(user, p) for p in permissions):
        raise HTTPException(403, "planting_read_forbidden")
    return permissions


def _admitted(rows, scope, user, permissions):
    """The one active season asked about, in a farm this account may read."""
    if len(rows) != 1 or rows[0]["season_id"] != scope.season_id:
        raise HTTPException(404, "active_field_season_unavailable")
    farm = rows[0]["farm_id"]
    if not user.farm_access_all and (
        not farm or not all(allowed_on_server_farm(user, p, str(farm)) for p in permissions)
    ):
        raise HTTPException(404, "active_field_season_unavailable")
    return rows[0]


async def read_owner_records(scope, user, permissions, now, *, irrigated):
    """Season row, surface assay and water proof from one read-only snapshot.

    Admission comes first: a refused account causes no assay or water read."""
    async with platform_runtime.tenant_connection(
        user, read_only=True, consistent_snapshot=True
    ) as conn:
        await require_server_farm_scope(conn, user)
        rows = await conn.fetch(
            """SELECT f.farm_id, f.area_ha, f.irrigation_type AS field_irrigation,
                      s.season_id, s.sowing_date, s.season_end, s.irrigation_type
               FROM fields f JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id
               WHERE f.field_id=$1 AND f.tenant_id=$2::uuid AND s.status='active'
               LIMIT 2""",
            scope.field_id,
            str(user.tenant_id),
        )
        row = _admitted(rows, scope, user, permissions)
        lab = await lab_store.soil_ece_evidence(
            conn, field_id=scope.field_id, tenant_id=str(user.tenant_id), include_legacy=True
        )
        water = await read_water(conn, scope.field_id, now) if irrigated else None
    return row, lab, water


async def load_field_evidence(req, user) -> dict:
    """Derive tenant and farm access from the session, never the request body."""
    scope = req.owner_scope
    permissions = _permitted(req, user)
    now = datetime.now(UTC)
    row, lab, water = await read_owner_records(
        scope, user, permissions, now, irrigated=bool(req.irrigated)
    )
    area = float(row["area_ha"] or 0)
    data = {
        "field_id": scope.field_id,
        "season_id": scope.season_id,
        "area_ha": area if math.isfinite(area) and area > 0 else None,
        "sowing_date": row["sowing_date"],
        "season_end": row["season_end"],
        "irrigation_type": normalize_irrigation_type(row["irrigation_type"])
        or normalize_irrigation_type(row.get("field_irrigation")),
        "surface": _surface(lab),
        "read_at": now.isoformat(),
    }
    if req.irrigated:
        data["water"] = water
    return data


def apply_evidence(req, data):
    """Use only the resolved assay for its own quantity. Preserve disagreements."""
    s = req.scenario
    holds, conflicts = [], []
    if data["area_ha"] is None:
        holds.append("owner_area")
    elif s.area_ha > data["area_ha"]:
        conflicts.append("owner_area")
    system = data["irrigation_type"]
    if (
        (system in {"drip", "pivot", "flood", "sprinkler", "subsurface"} and req.irrigated is False)
        or (system == "rainfed" and req.irrigated is True)
        or (data["sowing_date"] and s.start_date != data["sowing_date"])
        or (data["season_end"] and s.start_date > data["season_end"])
    ):
        conflicts.append("owner_season")
    elif req.irrigated is False and system != "rainfed":
        holds.append("owner_season")

    def reconcile(part, supplied, resolved):
        status = data[part]["status"]
        if status != "AVAILABLE":
            (conflicts if status == "CONFLICT" else holds).append("owner_" + part)
            return dict.fromkeys(supplied)
        if any(
            v is not None and not math.isclose(v, resolved[k], rel_tol=1e-12, abs_tol=0.0)
            for k, v in supplied.items()
        ):
            conflicts.append("owner_" + part)
        return resolved

    updates = reconcile(
        "surface",
        {"surface_ece_ds_m": s.surface_ece_ds_m},
        {"surface_ece_ds_m": data["surface"]["value"]},
    )
    if req.irrigated and s.supply:
        assays = reconcile(
            "water", {k: getattr(s.supply, k) for k in _ASSAYS}, data["water"]["values"]
        )
        updates["supply"] = s.supply.model_copy(update=assays)
    elif req.irrigated:
        holds.append("owner_water")
    return req.model_copy(update={"scenario": s.model_copy(update=updates)}), holds, conflicts


def mark_owner_result(out, evidence, holds, conflicts, start_date):
    out["field_evidence"] = evidence
    out["note_ar"] = (
        "مقارنة افتراضية. تخص قراءات الحقل السطح وماء الري فقط. تبقى مدخلات المناخ والجذور والضخ والجدوى فرضيات للمراجعة."
    )
    end = evidence["season_end"]
    available_days = (end - start_date).days + 1 if end else None
    blocked = set()
    for i, row in enumerate(out["comparison"]):
        profile = crop_kc_profile(row["crop"])
        if (
            available_days is not None
            and profile
            and profile.total_season_days > available_days
            and "owner_season" not in conflicts
        ):
            row["conflicts"].append("owner_season")
        row["missing"].extend(holds)
        row["conflicts"].extend(conflicts)
        if holds or row["conflicts"]:
            blocked.add(i)
            if row["conflicts"]:
                row["status"] = "CONFLICT"
            elif not row["limits"]:
                row["status"] = "UNKNOWN"
        if row["status"] != "CONDITIONAL":
            row["economics"] = None
            if row["orchard"]:
                row["orchard"].update(npv=None, discounted_payback_years=None)
    if blocked:
        out["mix"] = None
        out["comparison_order"] = [i for i in out["comparison_order"] if i not in blocked]
    return out
