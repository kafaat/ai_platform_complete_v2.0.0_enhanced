"""api/routers/equipment.py — المعدّات والصيانة (Equipment & Maintenance)
========================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ الأربع حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.equipment_intelligence import summarize_equipment
from fastapi import APIRouter, Depends, HTTPException, Query

from api.command_store import CommandStore
from api.equipment_models import (
    EquipmentRequest,
    MaintenanceRequest,
)
from api.idempotency import _idem_key, _idempotent, model_digest
from api.platform_runtime import (
    _emit_domain_event,
    _parse_date,
    get_pool,
    require_permission,
    tenant_connection,
)

router = APIRouter()


@router.post("/api/v1/equipment", status_code=201)
async def create_equipment(
    req: EquipmentRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.EQUIPMENT_MANAGE)),
):
    import uuid as _uuid

    equipment_id = "eqp_" + _uuid.uuid4().hex[:12]
    purchase = _parse_date(req.purchase_date, "purchase_date")
    async with tenant_connection(user) as conn:

        async def _work():
            await conn.execute(
                """INSERT INTO equipment
                    (equipment_id, tenant_id, name, type, operating_hours, purchase_date, notes)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7)""",
                equipment_id,
                str(user.tenant_id),
                req.name,
                req.type,
                req.operating_hours,
                purchase,
                req.notes,
            )
            await _emit_domain_event(
                conn,
                user,
                "EQUIPMENT_CREATED",
                "equipment",
                equipment_id,
                {"name": req.name, "type": req.type},
            )
            return {
                "equipment_id": equipment_id,
                "name": req.name,
                "message_ar": "سُجّلت المعدّة",
            }

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="equipment.create",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"equipment_id": equipment_id},
                request_digest=model_digest(req),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/equipment")
async def list_equipment(
    user: UserSchema = Depends(require_permission(Permission.EQUIPMENT_VIEW)),
    summary: bool = Query(
        False,
        description=(
            "Attach the equipment_intelligence fleet summary alongside the assets. "
            "Recorded planned service dates are evaluated; missing meter policy stays unknown."
        ),
    ),
):
    """List tenant equipment, optionally with the governed fleet-readiness summary.

    The summary is opt-in so the default response shape is unchanged. It is folded into
    this existing route rather than added as a new one, keeping the platform domain-route
    budget untouched (the INT-004A precedent).

    A pending scheduled service with a recorded date is independent evidence. The
    meter policy and last-service meter baseline are still absent; never infer them.
    Only planned scheduled service without a recorded completion contributes a date.
    """
    async with tenant_connection(user) as conn:
        if summary:
            rows = await conn.fetch(
                "SELECT e.equipment_id, e.name, e.type, e.status, e.operating_hours, "
                "e.purchase_date, (SELECT MIN(m.scheduled_date) "
                "FROM equipment_maintenance m WHERE m.equipment_id = e.equipment_id "
                "AND m.tenant_id = e.tenant_id AND m.kind = 'scheduled' "
                "AND m.status = 'planned' AND m.performed_date IS NULL) AS next_service_date "
                "FROM equipment e WHERE e.tenant_id = $1::uuid ORDER BY e.type, e.name",
                str(user.tenant_id),
            )
        else:
            rows = await conn.fetch(
                "SELECT equipment_id, name, type, status, operating_hours, purchase_date "
                "FROM equipment WHERE tenant_id = $1::uuid ORDER BY type, name",
                str(user.tenant_id),
            )
    assets = [
        {
            "equipment_id": r["equipment_id"],
            "name": r["name"],
            "type": r["type"],
            "status": r["status"],
            "operating_hours": float(r["operating_hours"]),
            "purchase_date": r["purchase_date"].isoformat() if r["purchase_date"] else None,
        }
        for r in rows
    ]
    if not summary:
        return assets
    for asset, row in zip(assets, rows, strict=True):
        scheduled = row["next_service_date"]
        if scheduled is not None:
            asset["next_service_date"] = scheduled.isoformat()
    return {"assets": assets, "intelligence": summarize_equipment(assets=assets).to_dict()}


@router.post("/api/v1/equipment/{equipment_id}/maintenance", status_code=201)
async def log_maintenance(
    equipment_id: str,
    req: MaintenanceRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.EQUIPMENT_MANAGE)),
):
    import uuid as _uuid

    maintenance_id = "mnt_" + _uuid.uuid4().hex[:12]
    sched = _parse_date(req.scheduled_date, "scheduled_date")
    performed = _parse_date(req.performed_date, "performed_date")
    async with tenant_connection(user) as conn:

        async def _work():
            exists = await conn.fetchval(
                "SELECT 1 FROM equipment WHERE equipment_id = $1 AND tenant_id = $2::uuid",
                equipment_id,
                str(user.tenant_id),
            )
            if not exists:
                raise HTTPException(status_code=404, detail="المعدّة غير موجودة")
            await conn.execute(
                """INSERT INTO equipment_maintenance
                    (maintenance_id, tenant_id, equipment_id, kind, status,
                     scheduled_date, performed_date, cost_usd, notes)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9)""",
                maintenance_id,
                str(user.tenant_id),
                equipment_id,
                req.kind,
                req.status,
                sched,
                performed,
                req.cost_usd,
                req.notes,
            )
            # عطل قيد التنفيذ ⇒ حدّث حالة المعدّة (تتبّع تشغيليّ)
            if req.kind == "breakdown" and req.status == "planned":
                await conn.execute(
                    "UPDATE equipment SET status = 'broken' "
                    "WHERE equipment_id = $1 AND tenant_id = $2::uuid",
                    equipment_id,
                    str(user.tenant_id),
                )
            await _emit_domain_event(
                conn,
                user,
                "MAINTENANCE_LOGGED",
                "equipment_maintenance",
                maintenance_id,
                {"equipment_id": equipment_id, "kind": req.kind, "status": req.status},
            )
            return {"maintenance_id": maintenance_id, "message_ar": "سُجّلت الصيانة"}

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="equipment.maintenance.log",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"equipment_id": equipment_id, "maintenance_id": maintenance_id},
                request_digest=model_digest(req, equipment_id),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/equipment/{equipment_id}/maintenance")
async def list_maintenance(
    equipment_id: str,
    user: UserSchema = Depends(require_permission(Permission.EQUIPMENT_VIEW)),
):
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            "SELECT maintenance_id, kind, status, scheduled_date, performed_date, cost_usd, notes "
            "FROM equipment_maintenance WHERE equipment_id = $1 AND tenant_id = $2::uuid "
            "ORDER BY COALESCE(performed_date, scheduled_date) DESC NULLS LAST",
            equipment_id,
            str(user.tenant_id),
        )
    return [
        {
            "maintenance_id": r["maintenance_id"],
            "kind": r["kind"],
            "status": r["status"],
            "scheduled_date": r["scheduled_date"].isoformat() if r["scheduled_date"] else None,
            "performed_date": r["performed_date"].isoformat() if r["performed_date"] else None,
            "cost_usd": float(r["cost_usd"]) if r["cost_usd"] is not None else None,
            "notes": r["notes"],
        }
        for r in rows
    ]
