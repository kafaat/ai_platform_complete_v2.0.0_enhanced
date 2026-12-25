"""api/routers/economics.py — اقتصاديّات المزرعة (Farm Economics)
==============================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد
تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from core import authorization
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from api import farm_scope, platform_runtime
from api.farm_economics import (
    break_even_price,
    cost_categories,
    design_field_levelling,
    estimate_earthworks_cost,
    estimate_fertilizer_cost,
    estimate_pumping_cost,
    feasibility,
)
from api.feasibility_models import (
    FeasibilityRequest,
    FieldLevellingRequest,
    LevellingDesign,
    canonical_digest,
)
from api.persisted_canonical_repositories import (
    booked_expenses,
    log_contradicting_schedules,
    stored_nutrient_seasons,
)
from api.platform_runtime import get_current_user
from shared.agronomy.scheduled_depth import DEPTH_BEHIND_VOLUME_SQL

# What a refusal may repeat of what was sent: a request this short, in characters. A survey is longer
# after its first marks, whatever separates its lines, whatever it is called and however it is sent.
_ECHOED_REQUEST = 300
_ECHOED_NAME = 40
_TOLD_KEYS = 20


def _repeatable(step, *, echo: bool) -> bool:
    """Whether a refusal may repeat this part of a path. The caller chose some of these names, and in
    a long request a name with two digits can be a mark of the survey; no field here has two."""
    if isinstance(step, int):
        return True
    return len(step) <= _ECHOED_NAME and (echo or sum(map(str.isnumeric, step)) < 2)


async def _name_ignored_keys(result: dict, request: Request | None) -> dict:
    """Name the sections of a budget request that were not read, in ``ignored_request_keys``.

    ``FeasibilityRequest`` ignores a name it does not know, and older callers may send one, so it is
    not refused. A misspelled optional scenario must still not vanish without a word. The notice is
    added after the digest: it describes the request, not the estimate.
    """
    body = await request.json() if request is not None else {}
    unread = [name for name in body if name not in FeasibilityRequest.model_fields]
    if unread:
        # A lone surrogate cannot be sent back at all, and a control or direction mark should not be.
        plain = (n for n in unread if n and n.isprintable() and _repeatable(n, echo=False))
        told = sorted(plain)[:_TOLD_KEYS]
        result["ignored_request_keys"] = told + ["…"] * (len(told) < len(unread))
    return result


def _budget_errors(exc: RequestValidationError, *, echo: bool) -> RequestValidationError:
    """The budget's own errors, at the paths its callers know (``body.total_cost``).

    The body is a levelling request or a budget, and Pydantic names the model it tried in each
    path. This request names no levelling design, so that model's errors say nothing about it.

    ``echo`` says whether what was sent goes back too (``input``, ``ctx``).
    """
    details = []
    for error in exc.errors():
        where, *path = error["loc"]
        model = str(path[0]) if path else ""  # "function-after[validator(), FeasibilityRequest]"
        if FieldLevellingRequest.__name__ in model:
            continue
        if FeasibilityRequest.__name__ in model:
            path = path[1:]
        path = [step if _repeatable(step, echo=echo) else "…" for step in path]
        kept = error if echo else {key: error[key] for key in ("type", "msg")}
        details.append({**kept, "loc": (where, *path)})
    return RequestValidationError(details, body=exc.body)


class _EconomicsValidationRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                if isinstance(exc.body, dict) and "levelling_design" in exc.body:
                    raise HTTPException(422, detail="invalid_levelling_design") from exc
                told = _budget_errors(exc, echo=False)
                if (
                    isinstance(exc.body, dict)
                    and exc.body.get("earthworks_cost_scenario")
                    and any("earthworks_cost_scenario" in error["loc"] for error in told.errors())
                ):
                    raise HTTPException(422, detail="invalid_earthworks_cost_scenario") from exc
                # A survey can stand anywhere in a wrong request, under any name.
                if len(repr(exc.body)) + len(request.url.query) <= _ECHOED_REQUEST:
                    try:
                        return await request_validation_exception_handler(
                            request, _budget_errors(exc, echo=True)
                        )
                    except ValueError:
                        pass  # Pydantic can retain a nonfinite JSON number in input or ctx.
                return await request_validation_exception_handler(request, told)

        return handler


router = APIRouter(route_class=_EconomicsValidationRoute)

# Stored recommendation-only MPC schedules (v179) referenced by ``derived_from`` periods.
# SELECT only; the tenant is bound by RLS (tenant_connection) AND by this predicate.
_STORED_MPC_SCHEDULES_SQL = """
SELECT s.schedule_digest, s.payload
  FROM hourly_irrigation_mpc_schedules s
 WHERE s.tenant_id = $1::uuid AND s.schedule_digest = ANY($2::text[])
"""
# The authoritative row's field and season must agree with the digest-covered payload.
# Fields RLS applies the caller's farm scope in the same statement/snapshot.
_VISIBLE_MPC_SCHEDULES_SQL = (
    _STORED_MPC_SCHEDULES_SQL
    + """
   AND jsonb_typeof(s.payload->'field_id') = 'string'
   AND s.payload->>'field_id' = s.field_id
   AND jsonb_typeof(s.payload->'season_id') = 'string'
   AND s.payload->>'season_id' = s.season_id
   AND s.payload#>'{source_digests,water_state_digest}' = to_jsonb(s.water_state_digest::text)
   AND s.payload#>'{source_digests,irrigation_capability_digest}'
       = to_jsonb(s.irrigation_capability_digest::text)
   AND s.payload#>'{source_digests,commissioning_executability_digest}'
       = to_jsonb(s.commissioning_executability_digest::text)
   AND s.payload->'scheduled_irrigation_mm' = to_jsonb(s.scheduled_irrigation_mm)
   AND s.payload->'scheduled_volume_m3' = to_jsonb(s.scheduled_volume_m3)
   AND s.payload->'status' = to_jsonb(s.status)
   AND EXISTS (
       SELECT 1 FROM fields f
       CROSS JOIN LATERAL (
           SELECT s.scheduled_irrigation_mm > 0 AND s.scheduled_volume_m3 > 0
                  AND f.area_ha > 0
                  -- Each hourly action rounds depth and volume to six places. The volume is
                  -- pumped water: it fills the gross depth.
                  AND abs(s.scheduled_volume_m3::numeric
                        - """
    + DEPTH_BEHIND_VOLUME_SQL
    + """ * 10 * f.area_ha)
                      <= (s.horizon_hours + 1) * 0.0000005 * (1 + 10 * f.area_ha)
                  AS area_matches
       ) current_field
        WHERE f.tenant_id = s.tenant_id AND f.field_id = s.field_id
          AND (
              -- Historical periods keep their recorded area. Holds cannot
              -- establish a depth/volume ratio for an active season.
              EXISTS (
                  SELECT 1 FROM seasons x
                   WHERE x.tenant_id=s.tenant_id AND x.field_id=s.field_id
                     AND x.season_id=s.season_id
                     AND (x.status='closed' OR (x.status='active' AND current_field.area_matches))
              )
              OR (
                  -- Legacy solver-only imports may predate the field catalogue.
                  -- Reject any operational trace even if one marker is missing.
                  NOT (s.payload ?| ARRAY[
                      'orchestration_digest','mode','facts_source','knowledge_context',
                      'hourly_weather_product_digest','hourly_weather_source',
                      'hourly_weather_quality','aquifer_allocation'
                  ])
                  AND NOT ((s.payload->'source_digests') ?| ARRAY[
                      'hourly_weather_product_digest','aquifer_allocation_digest'
                  ])
                  AND (f.area_ha IS NULL OR current_field.area_matches)
                  AND NOT EXISTS (
                      SELECT 1 FROM seasons x
                       WHERE x.tenant_id=s.tenant_id AND x.field_id=s.field_id
                  )
              )
          )
   )
"""
)


async def load_stored_mpc_schedules(
    conn, *, tenant_id: str, digests: list[str]
) -> dict[str, dict[str, Any]]:
    """``{schedule_digest: payload}`` of stored schedules whose field the caller can see.

    Always field-scoped and season-consistent: there is no tenant-only mode.
    Unknown digests and schedules of a
    field outside the caller's farms are both absent, so they answer alike.
    """
    tenant_id = str(UUID(str(tenant_id)))
    rows = await conn.fetch(_VISIBLE_MPC_SCHEDULES_SQL, tenant_id, digests)
    stored: dict[str, dict[str, Any]] = {}
    for row in rows:
        payload = row["payload"]
        stored[str(row["schedule_digest"]).strip()] = (
            json.loads(payload) if isinstance(payload, str) else dict(payload)
        )
    if hidden := [digest for digest in digests if digest not in stored]:
        await log_contradicting_schedules(conn, tenant_id=tenant_id, digests=hidden)
    return stored


async def _resolve_stored_schedules(req: FeasibilityRequest, user: UserSchema) -> None:
    """Resolve stored references, then refuse any MPC schedule of another tenant."""
    scenario = req.lifecycle_scenario
    if scenario is None:
        return
    digests = scenario.stored_schedule_digests()
    if digests:  # without stored references the database is not touched
        await _attach_stored_schedules(scenario, digests, user)
    try:
        scenario.require_caller_tenant(str(user.tenant_id))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _attach_stored_schedules(scenario, digests: list[str], user: UserSchema) -> None:
    try:
        tenant_id = str(UUID(str(user.tenant_id)))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="derived_from: stored schedules need a UUID tenant"
        ) from exc
    try:
        async with platform_runtime.tenant_connection(user) as conn:
            stored = await load_stored_mpc_schedules(conn, tenant_id=tenant_id, digests=digests)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise platform_runtime._db_unavailable("قراءة جداول الريّ الساعيّة المخزَّنة", exc) from exc
    try:
        scenario.attach_stored_schedules(stored)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# The v134 geometry and its version are read atomically under farm RLS. Only
# transform fields within the requested WGS84 UTM zone and hemisphere.
_FIELD_DESIGN_SQL = """
SELECT farm_id, geometry_version,
       CASE WHEN ST_SRID(g) = 4326 AND ST_GeometryType(g) = 'ST_Polygon'
             AND ST_NDims(g) = 2 AND NOT ST_IsEmpty(g) AND ST_IsValid(g)
             AND ST_NPoints(g) <= 512
             AND ST_XMin(g) >= ($3::integer % 100) * 6 - 186
             AND ST_XMax(g) <= ($3::integer % 100) * 6 - 180
             AND ST_YMin(g) >= CASE WHEN $3::integer < 32700 THEN 0 ELSE -80 END
             AND ST_YMax(g) <= CASE WHEN $3::integer < 32700 THEN 84 ELSE 0 END
            THEN ST_AsGeoJSON(ST_Transform(g, $3::integer), 9, 0)
       END AS projected
  FROM (
    SELECT farm_id, geometry_version, ST_GeomFromGeoJSON(geometry::text) AS g
      FROM fields WHERE tenant_id = $1::uuid AND field_id = $2
        AND ($4::boolean OR farm_id = ANY($5::text[]))
  ) visible_field
"""


async def _preview_levelling(design: LevellingDesign, user: UserSchema, request: Request):
    permissions = (authorization.Permission.FIELD_VIEW, authorization.Permission.ACTIVITY_PLAN)
    for permission in permissions:
        platform_runtime.require_permission(permission)(user=user, request=request)
    tenant_id = str(user.tenant_id)
    try:
        async with platform_runtime.tenant_connection(user, read_only=True) as conn:
            await farm_scope.require_server_farm_scope(conn, user)
            farms = authorization.farm_restriction(user)  # None: every farm of the tenant
            row = await conn.fetchrow(
                _FIELD_DESIGN_SQL,
                tenant_id,
                design.field_id,
                int(design.plane.crs[5:]),
                farms is None,
                sorted(farms or ()),
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise platform_runtime._db_unavailable("قراءة حدود الحقل للتسوية", exc) from exc
    if (
        row is None
        or (not row["farm_id"] and farms is not None)
        or not all(
            farm_scope.allowed_on_server_farm(user, permission, row["farm_id"])
            for permission in permissions
        )
    ):
        raise HTTPException(404, detail="field_not_found")
    version = row["geometry_version"]
    if design.expected_geometry_version is not None and version != design.expected_geometry_version:
        raise HTTPException(409, detail="field_geometry_changed")
    if row["projected"] is None:
        raise HTTPException(422, detail="field_boundary_or_zone_unavailable")
    try:
        return await run_in_threadpool(
            design_field_levelling,
            design,
            tenant_id=tenant_id,
            geometry_version=version,
            polygon=json.loads(row["projected"]),
        )
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(422, detail="invalid_levelling_design") from exc


@router.get("/api/v1/economics/cost-categories")
def economics_categories_endpoint():
    """بنود التكلفة القياسيّة لبناء تقدير الجدوى."""
    return cost_categories()


@router.post("/api/v1/economics/feasibility")
async def economics_feasibility_endpoint(
    req: FieldLevellingRequest | FeasibilityRequest,
    user: UserSchema = Depends(get_current_user),
    request: Request = None,
):
    """جدوى المحصول: الإيراد المتوقّع + صافي الربح + الهامل + فحص السوق.

    ``lifecycle_scenario`` options may derive annual water/energy from a governed hourly
    schedule (``derived_from``); a schedule referenced by digest only is read from this
    tenant's stored schedules before costing.

    A key this request does not have is not read; the answer names it in ``ignored_request_keys``.

    Send only ``levelling_design`` to assess the field's earthworks without a budget.
    """
    if isinstance(req, FieldLevellingRequest):
        return await _preview_levelling(req.levelling_design, user, request)
    nutrient_report = None
    if req.nutrient_scope is not None:
        platform_runtime.require_permission(authorization.Permission.FIELD_VIEW)(
            user=user, request=request
        )
        try:
            async with platform_runtime.tenant_connection(user) as conn:
                nutrient_report = await stored_nutrient_seasons(
                    conn, str(user.tenant_id), req.nutrient_scope
                )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(422, detail="unavailable_nutrient_comparison") from exc
        except Exception as exc:
            raise platform_runtime._db_unavailable("قراءة ميزانيات المغذيات", exc) from exc
    expenses = None
    if req.expense_scope is not None:
        platform_runtime.require_permission(authorization.Permission.ACTIVITY_VIEW)(
            user=user, request=request
        )
        try:
            async with platform_runtime.tenant_connection(user) as conn:
                expenses = await booked_expenses(conn, str(user.tenant_id), req.expense_scope)
        except HTTPException:
            raise
        except Exception as exc:
            raise platform_runtime._db_unavailable("قراءة مصروفات الموسم", exc) from exc
    if req.fertilizer_cost_scenario is not None:
        # Preserve the permission and strict revocation policy of manual 4R planning.
        platform_runtime.require_permission(authorization.Permission.ACTIVITY_PLAN)(
            user=user, request=request
        )
        try:
            fertilizer_quote = estimate_fertilizer_cost(req.fertilizer_cost_scenario, req.area_ha)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, detail="invalid_fertilizer_cost_scenario") from exc
    else:
        fertilizer_quote = None
    if req.earthworks_cost_scenario is not None:
        platform_runtime.require_permission(authorization.Permission.ACTIVITY_PLAN)(
            user=user, request=request
        )
        try:
            earthworks_quote = await run_in_threadpool(
                estimate_earthworks_cost, req.earthworks_cost_scenario
            )
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, detail="invalid_earthworks_cost_scenario") from exc
    else:
        earthworks_quote = None
    await _resolve_stored_schedules(req, user)
    result = feasibility(
        req.area_ha,
        req.yield_t_per_ha,
        req.price_per_t,
        req.costs,
        req.total_cost,
    )
    if req.water_cost_scenario is not None:
        result["water_cost_scenario"] = estimate_pumping_cost(req.water_cost_scenario, req.area_ha)
    if req.lifecycle_scenario is not None:
        evaluation = req.lifecycle_scenario.evaluate()
        if (
            req.expected_lifecycle_digest is not None
            and req.expected_lifecycle_digest != evaluation["evaluation_digest"]
        ):
            raise HTTPException(409, detail="lifecycle_evaluation_changed")
        result["lifecycle_scenario"] = evaluation
    if nutrient_report is not None:
        result["nutrient_comparison"] = nutrient_report
    if expenses is not None:
        result["season_expenses"] = expenses
    if fertilizer_quote is not None:
        result["fertilizer_cost_scenario"] = fertilizer_quote
    if earthworks_quote is not None:
        result["earthworks_cost_scenario"] = earthworks_quote
    if not req.include_feasibility_digest and req.expected_feasibility_digest is None:
        return await _name_ignored_keys(result, request)
    # Bind the actual snapshot, including the resolved ledger evidence. Pins are
    # preconditions, not inputs. Never return the old result on failed validation.
    try:
        fingerprint = canonical_digest(
            {
                "schema": "feasibility.v1",
                "tenant": str(user.tenant_id),
                "inputs": req.model_dump(
                    mode="json",
                    exclude={
                        "expected_lifecycle_digest",
                        "expected_feasibility_digest",
                        "include_feasibility_digest",
                    },
                ),
                "result": result,
            }
        )
    except ValueError as exc:
        raise HTTPException(422, detail="invalid_feasibility_inputs") from exc
    if (
        req.expected_feasibility_digest is not None
        and req.expected_feasibility_digest != fingerprint
    ):
        raise HTTPException(409, detail="feasibility_evaluation_changed")
    result["feasibility_digest"] = fingerprint
    return await _name_ignored_keys(result, request)


@router.get("/api/v1/economics/break-even")
def economics_break_even_endpoint(area_ha: float, yield_t_per_ha: float, total_cost: float):
    """سعر التعادل: أدنى سعر/طن يغطّي التكاليف."""
    return break_even_price(area_ha, yield_t_per_ha, total_cost)
