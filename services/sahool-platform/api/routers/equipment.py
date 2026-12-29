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

import json

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.equipment_intelligence import summarize_equipment
from fastapi import APIRouter, Depends, HTTPException, Query

from api.command_store import CommandStore
from api.equipment_models import (
    EquipmentRequest,
    MaintenanceRequest,
)
from api.idempotency import _idem_key, _idempotent, model_digest, request_digest
from api.platform_runtime import (
    _emit_domain_event,
    _parse_date,
    get_pool,
    require_permission,
    tenant_connection,
)

router = APIRouter()


_INSPECTION_REFERENCE_COLUMN = """
    SELECT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid = to_regclass('public.equipment_maintenance')
          AND attname = 'inspection_reference' AND attnum > 0 AND NOT attisdropped
    )
"""


def _maintenance_digest(req: MaintenanceRequest, equipment_id: str) -> str:
    # Preserve pre-v295 command digests when the optional pointer is absent or null.
    if req.inspection_reference is None:
        return request_digest(
            {
                "scope": equipment_id,
                "request": req.model_dump(mode="json", exclude={"inspection_reference"}),
            }
        )
    return model_digest(req, equipment_id)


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
        # A cached command result must not bypass the field visibility check on a replay.
        if req.inspection_reference is not None and not await conn.fetchval(
            "SELECT 1 FROM fields WHERE tenant_id = $1::uuid AND field_id = $2",
            str(user.tenant_id),
            req.inspection_reference.field_id,
        ):
            raise HTTPException(409, detail="inspection_reference_not_current")

        async def _work():
            exists = await conn.fetchval(
                "SELECT 1 FROM equipment WHERE equipment_id = $1 AND tenant_id = $2::uuid",
                equipment_id,
                str(user.tenant_id),
            )
            if not exists:
                raise HTTPException(status_code=404, detail="المعدّة غير موجودة")
            args = (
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
            reference = (
                req.inspection_reference.model_dump(mode="json")
                if req.inspection_reference is not None
                else None
            )
            if reference is None:
                await conn.execute(
                    """INSERT INTO equipment_maintenance
                        (maintenance_id, tenant_id, equipment_id, kind, status,
                         scheduled_date, performed_date, cost_usd, notes)
                       VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9)""",
                    *args,
                )
            else:
                if not await conn.fetchval(_INSPECTION_REFERENCE_COLUMN):
                    raise HTTPException(409, detail="inspection_maintenance_schema_unavailable")
                try:
                    # The DB guard reads the owner's current evidence under the same
                    # transaction and serialises conflicting changes. No caller assertion
                    # can grant approval, and no field-management row is written here.
                    await conn.execute(
                        """INSERT INTO equipment_maintenance
                            (maintenance_id, tenant_id, equipment_id, kind, status,
                             scheduled_date, performed_date, cost_usd, notes, inspection_reference)
                           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)""",
                        *args,
                        json.dumps(reference),
                    )
                except Exception as exc:  # noqa: BLE001 - map only the two expected SQL states
                    if getattr(exc, "sqlstate", None) == "SH020":
                        raise HTTPException(409, detail="inspection_reference_not_current") from exc
                    if (
                        getattr(exc, "sqlstate", None) == "23505"
                        and getattr(exc, "constraint_name", None)
                        == "uq_equipment_maintenance_inspection_version"
                    ):
                        raise HTTPException(409, detail="inspection_maintenance_exists") from exc
                    raise
            # عطل قيد التنفيذ ⇒ حدّث حالة المعدّة (تتبّع تشغيليّ)
            if req.kind == "breakdown" and req.status == "planned":
                await conn.execute(
                    "UPDATE equipment SET status = 'broken' "
                    "WHERE equipment_id = $1 AND tenant_id = $2::uuid AND status <> 'retired'",
                    equipment_id,
                    str(user.tenant_id),
                )
            # A finished repair returns it to work; a retired or serviced one keeps its status, and
            # so does one whose breakdown is newer (a day's grace: local dates, UTC timestamps).
            elif req.kind == "repair" and req.status == "done" and performed is not None:
                await conn.execute(
                    "UPDATE equipment SET status = 'operational' "
                    "WHERE equipment_id = $1 AND tenant_id = $2::uuid AND status = 'broken' "
                    "AND NOT EXISTS (SELECT 1 FROM equipment_maintenance b "
                    "WHERE b.equipment_id = $1 AND b.tenant_id = $2::uuid "
                    "AND b.kind = 'breakdown' AND b.status = 'planned' "
                    "AND LEAST(b.scheduled_date, b.created_at::date) > $3::date + 1)",
                    equipment_id,
                    str(user.tenant_id),
                    performed,
                )
            payload: dict[str, object] = {
                "equipment_id": equipment_id,
                "kind": req.kind,
                "status": req.status,
            }
            result: dict[str, object] = {
                "maintenance_id": maintenance_id,
                "message_ar": "سُجّلت الصيانة",
            }
            if reference is None:
                await _emit_domain_event(
                    conn,
                    user,
                    "MAINTENANCE_LOGGED",
                    "equipment_maintenance",
                    maintenance_id,
                    payload,
                )
            else:
                await _emit_domain_event(
                    conn,
                    user,
                    "MAINTENANCE_LOGGED",
                    "equipment_maintenance",
                    maintenance_id,
                    # The events history is tenant-scoped, not farm-scoped, so the
                    # field/task/digest pointer stays in equipment_maintenance, whose
                    # readback checks field visibility. The event records only the binding.
                    payload | {"inspection_bound": True},
                    critical=True,
                )
                result["inspection_reference"] = reference
            return result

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
                request_digest=_maintenance_digest(req, equipment_id),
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
        if await conn.fetchval(_INSPECTION_REFERENCE_COLUMN):
            rows = await conn.fetch(
                """SELECT m.maintenance_id, m.kind, m.status, m.scheduled_date,
                          m.performed_date, m.cost_usd, m.notes,
                          CASE WHEN EXISTS (
                              SELECT 1 FROM fields f WHERE f.tenant_id = m.tenant_id
                              AND f.field_id = m.inspection_reference->>'field_id'
                          ) THEN m.inspection_reference::text END AS inspection_reference_json
                   FROM equipment_maintenance m
                   WHERE m.equipment_id = $1 AND m.tenant_id = $2::uuid
                   ORDER BY COALESCE(m.performed_date, m.scheduled_date) DESC NULLS LAST""",
                equipment_id,
                str(user.tenant_id),
            )
        else:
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
        | (
            {"inspection_reference": json.loads(r["inspection_reference_json"])}
            if r.get("inspection_reference_json") is not None
            else {}
        )
        for r in rows
    ]
