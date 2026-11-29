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

from core.equipment_intelligence import summarize_equipment
from fastapi import APIRouter, Depends, HTTPException, Query

from api.equipment_models import (
    EquipmentRequest,
    InspectionWorkOrderRef,
    MaintenanceRequest,
)
from api.idempotency import model_digest
from api.main import (
    CommandStore,
    Permission,
    UserSchema,
    _emit_domain_event,
    _idem_key,
    _idempotent,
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
                "FROM equipment e ORDER BY e.type, e.name"
            )
        else:
            rows = await conn.fetch(
                "SELECT equipment_id, name, type, status, operating_hours, purchase_date "
                "FROM equipment ORDER BY type, name"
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
                "SELECT 1 FROM equipment WHERE equipment_id = $1", equipment_id
            )
            if not exists:
                raise HTTPException(status_code=404, detail="المعدّة غير موجودة")
            # Madar #321: نسخة معتمدة ⇒ أمرٌ واحد؛ الإعادة تُرجِع القائم ولو تقادمت النسخة (انظر أدناه).
            if req.inspection is not None:
                replay = await existing_inspection_work_order(
                    conn, str(user.tenant_id), equipment_id, req.inspection
                )
                if replay is not None:
                    return replay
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
            if req.inspection is not None:
                await link_inspection_work_order(
                    conn, user, maintenance_id, equipment_id, req.inspection
                )
            # عطل قيد التنفيذ ⇒ حدّث حالة المعدّة (تتبّع تشغيليّ)
            if req.kind == "breakdown" and req.status == "planned":
                await conn.execute(
                    "UPDATE equipment SET status = 'broken' WHERE equipment_id = $1", equipment_id
                )
            await _emit_domain_event(
                conn,
                user,
                "MAINTENANCE_LOGGED",
                "equipment_maintenance",
                maintenance_id,
                {"equipment_id": equipment_id, "kind": req.kind, "status": req.status}
                | (
                    {"inspection": inspection_link_view(req.inspection)}
                    if req.inspection is not None
                    else {}
                ),
            )
            result = {"maintenance_id": maintenance_id, "message_ar": "سُجّلت الصيانة"}
            if req.inspection is not None:
                result |= {
                    "inspection": inspection_link_view(req.inspection),
                    "replayed": False,
                }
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
    # أمر صيانة فُتح من تفتيشٍ معتمد يحمل في القراءة أيضاً نسخة الدليل وبصمتها (Madar #321).
    async with tenant_connection(user) as conn:
        rows = await maintenance_rows(conn, equipment_id)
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
        | maintenance_inspection_view(r)
        for r in rows
    ]


# ── أمر صيانة من تفتيشٍ معتمد (Madar #321، الهجرة v294) ─────────────────────────────
# مع ``MaintenanceRequest.inspection`` يصير صفّ equipment_maintenance أمرَ عملٍ مخطَّطاً مربوطاً
# بصفٍّ واحد في equipment_maintenance_inspection_links يحمل الحقل والمهمّة ورقم نسخة الدليل
# وبصمتها. حدود الملكيّة كما في v277: جداول التفتيش ملكُ field-management-service والمنصّة لا
# تقرؤها؛ مُشغِّل v294 يقرأ صفّ المهمّة FOR SHARE تحت دور المُنادي ومستأجره ويرفض نسخةً لا تطابق
# الحقل/البصمة/المعدّة (SH012)، أو حلّت محلّها أحدث (SH011)، أو لم تُعتمَد (SH009)، أو لم يعد
# اعتمادها قائماً (SH010). مرّة واحدة لكلّ نسخة: قفل استشاريّ على (المستأجر، المهمّة، النسخة)
# يجعل الطلب المتزامن الثاني يجد الرابط ويُعيده، والقيد الفريد يحمي أيّ كاتبٍ آخر.
# الإعادة تُجاب من الرابط قبل المُشغِّل عمداً: أمرٌ فُتح والنسخة حاليّة ومعتمدة تبقى إعادته 201
# ``replayed: true`` بالأمر نفسه ولو حلّت محلّ النسخة لاحقاً أحدثُ أو سُحب اعتمادها (عدم التكرار
# لا يُعيد تقييم ما ثبت). الردّ لا يحمل علماً «حاليّة»: حسابه يقرأ جداول التفتيش، والمنصّة لا تقرؤها.
# حدٌّ موروث من v277: فحص الصورة في المُشغِّل يقرأ scout_photo_evidence بلا قفلٍ يأخذه كاتب الصورة،
# فتغييرُ صورةٍ يُلتزَم في اللحظة نفسها قد يمرّ (نافذة ضيّقة، مسجّلة فجوةً لا مُغلَقة).
# الدوالّ في آخر الملفّ كي لا تنزاح مراسي أسطر المسارات أعلاه.

_INSPECTION_LINK_TABLE = "equipment_maintenance_inspection_links"

# رفوض مُشغِّل v294 والقيد الفريد: تعارضٌ مع الحالة المخزّنة، لا انقطاع قاعدة.
_INSPECTION_REFUSALS: dict[str, dict[str, str]] = {
    "SH009": {
        "error": "inspection_approval_required",
        "message": "لم تُعتمَد نسخة التفتيش هذه. يُفتَح أمر الصيانة من نسخةٍ معتمدة فقط",
    },
    "SH010": {
        "error": "inspection_approval_revoked",
        "message": "لم يعد اعتماد نسخة التفتيش قائماً (أُعيدت أو أُعيد فتح المهمة أو تغيّرت الصورة)",
    },
    "SH011": {
        "error": "inspection_version_superseded",
        "message": "حلّت محلّ نسخة التفتيش هذه نسخةٌ أحدث. حدّث البيانات",
    },
    "SH012": {
        "error": "inspection_work_order_reference_mismatch",
        "message": "مرجع التفتيش لا يطابق الحقل أو المهمة أو البصمة أو المعدّة المصرَّح بها",
    },
    "23505": {
        "error": "inspection_work_order_conflict",
        "message": "فُتح أمر صيانة لهذه النسخة بالتزامن. أعد الطلب لقراءته",
    },
}


def inspection_refusal(exc: Exception) -> HTTPException | None:
    """409 مسمّى لرفضٍ من v294، أو ``None`` لأيّ خطأ آخر (يبقى كما هو)."""
    detail = _INSPECTION_REFUSALS.get(getattr(exc, "sqlstate", None))
    return HTTPException(status_code=409, detail=detail) if detail else None


def inspection_link_view(ref: InspectionWorkOrderRef) -> dict:
    return {
        "field_id": ref.field_id,
        "task_id": str(ref.task_id),
        "evidence_version": ref.evidence_version,
        "evidence_digest": ref.evidence_digest,
    }


async def existing_inspection_work_order(
    conn, tenant_id: str, equipment_id: str, ref: InspectionWorkOrderRef
) -> dict | None:
    """يُسلسِل على النسخة ثمّ يُعيد أمرها القائم (إعادة) أو ``None`` (أوّل طلب).

    الإعادة لا تُعيد فحص الاعتماد: أمرٌ فُتح من نسخةٍ حاليّة يُعاد كما هو حتى بعد أن تتقادم.

    قبل v294 لا جدول للرابط: يُرفَض الطلب صراحةً (لا أمرَ صيانةٍ بلا رابطه).
    """
    if await conn.fetchval("SELECT to_regclass($1)", f"public.{_INSPECTION_LINK_TABLE}") is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inspection_work_order_unavailable",
                "message": "ربط أمر الصيانة بالتفتيش غير متاح قبل تطبيق الهجرة v294",
            },
        )
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"inspection-work-order:{tenant_id}:{ref.task_id}:{ref.evidence_version}",
    )
    row = await conn.fetchrow(
        """SELECT maintenance_id, equipment_id, field_id, evidence_digest
              FROM equipment_maintenance_inspection_links
             WHERE tenant_id = $1::uuid AND task_id = $2 AND evidence_version = $3""",
        tenant_id,
        ref.task_id,
        ref.evidence_version,
    )
    if row is None:
        return None
    stored = (row["equipment_id"], row["field_id"], str(row["evidence_digest"]).strip())
    if stored != (equipment_id, ref.field_id, ref.evidence_digest):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inspection_work_order_reference_mismatch",
                "message": "فُتح أمر صيانة لهذه النسخة بمرجعٍ آخر",
                "maintenance_id": row["maintenance_id"],
            },
        )
    return {
        "maintenance_id": row["maintenance_id"],
        "message_ar": "أمر الصيانة لهذه النسخة المعتمدة موجود",
        "inspection": inspection_link_view(ref),
        "replayed": True,
    }


async def link_inspection_work_order(
    conn, user, maintenance_id: str, equipment_id: str, ref: InspectionWorkOrderRef
) -> None:
    """يثبّت الرابط؛ رفض المُشغِّل أو القيد يصير 409 مسمّى وتُرتَدّ المعاملة كلّها."""
    try:
        await conn.execute(
            """INSERT INTO equipment_maintenance_inspection_links
                (maintenance_id, tenant_id, equipment_id, field_id, task_id, evidence_version,
                 evidence_digest, created_by)
               VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8)""",
            maintenance_id,
            str(user.tenant_id),
            equipment_id,
            ref.field_id,
            ref.task_id,
            ref.evidence_version,
            ref.evidence_digest,
            str(user.user_id),
        )
    except Exception as exc:  # noqa: BLE001 - only the named v294 refusals are translated
        named = inspection_refusal(exc)
        if named is None:
            raise
        raise named from exc


# قراءة الصيانة: صفوف equipment_maintenance كما كانت، ومعها رابط v294 إن وُجد. قبل v294 لا جدول
# للرابط فتبقى القراءة القديمة حرفيّاً (to_regclass لا يرفع خطأً ولا يُجهِض معاملة RLS).
_MAINTENANCE_SQL = (
    "SELECT maintenance_id, kind, status, scheduled_date, performed_date, cost_usd, notes "
    "FROM equipment_maintenance WHERE equipment_id = $1 "
    "ORDER BY COALESCE(performed_date, scheduled_date) DESC NULLS LAST"
)
_MAINTENANCE_LINKED_SQL = (
    "SELECT m.maintenance_id, m.kind, m.status, m.scheduled_date, m.performed_date, "
    "m.cost_usd, m.notes, l.field_id AS inspection_field_id, l.task_id AS inspection_task_id, "
    "l.evidence_version AS inspection_evidence_version, "
    "l.evidence_digest AS inspection_evidence_digest "
    "FROM equipment_maintenance m "
    "LEFT JOIN equipment_maintenance_inspection_links l "
    "ON l.tenant_id = m.tenant_id AND l.maintenance_id = m.maintenance_id "
    "WHERE m.equipment_id = $1 "
    "ORDER BY COALESCE(m.performed_date, m.scheduled_date) DESC NULLS LAST"
)


async def maintenance_rows(conn, equipment_id: str) -> list:
    """صفوف صيانة المعدّة، مع أعمدة ``inspection_*`` حين طُبِّقت v294 (NULL لأمرٍ بلا تفتيش)."""
    linked = await conn.fetchval("SELECT to_regclass($1)", f"public.{_INSPECTION_LINK_TABLE}")
    return await conn.fetch(
        _MAINTENANCE_SQL if linked is None else _MAINTENANCE_LINKED_SQL, equipment_id
    )


def maintenance_inspection_view(row) -> dict:
    """``{"inspection": {...}}`` لأمرٍ مربوط بنسخة تفتيش، و``{}`` لغيره (الشكل القديم بلا تغيير).

    تحت نطاق المزرعة (v287، سياسة v294 المقيِّدة) لا يرى المُنادي رابطَ حقلٍ محجوب عنه، فيظهر
    أمر الصيانة (المعدّات على مستوى المستأجر) بلا مرجع التفتيش.
    """
    keys = row.keys() if hasattr(row, "keys") else ()
    if "inspection_evidence_version" not in keys or row["inspection_evidence_version"] is None:
        return {}
    return {
        "inspection": {
            "field_id": row["inspection_field_id"],
            "task_id": str(row["inspection_task_id"]),
            "evidence_version": row["inspection_evidence_version"],
            "evidence_digest": str(row["inspection_evidence_digest"]).strip(),
        }
    }
