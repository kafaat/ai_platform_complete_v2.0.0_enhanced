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

from fastapi import APIRouter, Depends, HTTPException

from api import main
from api.farm_economics import break_even_price, cost_categories, estimate_pumping_cost, feasibility
from api.feasibility_models import FeasibilityRequest
from api.main import UserSchema, get_current_user
from api.routers.irrigation_mpc import _field_belongs_to_tenant

router = APIRouter()

# Stored recommendation-only MPC schedules (v179) referenced by ``derived_from`` periods.
# SELECT only; the tenant is bound by RLS (tenant_connection) AND by this predicate.
_STORED_MPC_SCHEDULES_SQL = """
SELECT schedule_digest, payload
  FROM hourly_irrigation_mpc_schedules
 WHERE tenant_id = $1::uuid AND schedule_digest = ANY($2::text[])
"""


async def load_stored_mpc_schedules(
    conn, *, tenant_id: str, digests: list[str]
) -> dict[str, dict[str, Any]]:
    """``{schedule_digest: payload}`` of this tenant's stored schedules — read, never computed."""
    rows = await conn.fetch(_STORED_MPC_SCHEDULES_SQL, str(UUID(str(tenant_id))), digests)
    stored: dict[str, dict[str, Any]] = {}
    for row in rows:
        payload = row["payload"]
        stored[str(row["schedule_digest"]).strip()] = (
            json.loads(payload) if isinstance(payload, str) else dict(payload)
        )
    return stored


async def visible_stored_mpc_schedules(
    user: UserSchema, stored: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Only the stored schedules whose field the caller can see.

    v179's RLS is tenant-only, so under farm scope a digest would still resolve a schedule of
    a field outside the caller's farms. The rule is the hourly route's own
    (``_field_belongs_to_tenant``: the field row is visible under ``tenant_connection``, fail
    closed); a schedule that fails it is dropped and so answers exactly like an unknown digest.
    """
    field_ids = {str(payload.get("field_id")) for payload in stored.values()}
    visible = {field_id for field_id in field_ids if await _field_belongs_to_tenant(user, field_id)}
    return {
        digest: payload
        for digest, payload in stored.items()
        if str(payload.get("field_id")) in visible
    }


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
        async with main.tenant_connection(user) as conn:
            stored = await load_stored_mpc_schedules(conn, tenant_id=tenant_id, digests=digests)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise main._db_unavailable("قراءة جداول الريّ الساعيّة المخزَّنة", exc) from exc
    # After the read's connection is released: the field check opens its own.
    stored = await visible_stored_mpc_schedules(user, stored)
    try:
        scenario.attach_stored_schedules(stored)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/v1/economics/cost-categories")
def economics_categories_endpoint():
    """بنود التكلفة القياسيّة لبناء تقدير الجدوى."""
    return cost_categories()


@router.post("/api/v1/economics/feasibility")
async def economics_feasibility_endpoint(
    req: FeasibilityRequest, user: UserSchema = Depends(get_current_user)
):
    """جدوى المحصول: الإيراد المتوقّع + صافي الربح + الهامل + فحص السوق.

    ``lifecycle_scenario`` options may derive annual water/energy from a governed hourly
    schedule (``derived_from``); a schedule referenced by digest only is read from this
    tenant's stored schedules before costing.
    """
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
        result["lifecycle_scenario"] = req.lifecycle_scenario.evaluate()
    return result


@router.get("/api/v1/economics/break-even")
def economics_break_even_endpoint(area_ha: float, yield_t_per_ha: float, total_cost: float):
    """سعر التعادل: أدنى سعر/طن يغطّي التكاليف."""
    return break_even_price(area_ha, yield_t_per_ha, total_cost)
