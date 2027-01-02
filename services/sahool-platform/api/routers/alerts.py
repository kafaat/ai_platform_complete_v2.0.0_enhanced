"""api/routers/alerts.py — التنبيهات الزراعيّة (Alerts)
===============================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: المسارات/الأذونات/المخرجات/الأحداث المُصدَرة/مخطّط OpenAPI
مطابقة تماماً لما كان في ``main.py`` — نُقلت الدوالّ الثلاث حرفيّاً مع تغيير ``@app``
إلى ``@router`` (بما فيها إصدار ALERT_CREATED/ALERT_ACKNOWLEDGED/FIELD_STATE_CHANGED
حرفيّاً عبر ``_emit_domain_event``).

الطبقة النقيّة (AlertSummary/AlertCreateRequest/_ALERT_*/_row_to_alert) نُقِلت إلى
``api.alert_models`` (تفكيك B1) وتُستورَد من هناك. محرّك التسليم ``_log_alert_deliveries``
وبقيّة المساعِدات (_idem_key/_idempotent/_assert_field_in_tenant/_emit_domain_event …)
تبقى في ``api.main`` وتُستورَد من هنا. ``CommandStore`` من وحدتها ``api.command_store``
مباشرةً. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

from importlib import import_module

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserRole, UserSchema
from core.farm_operations_ledger import LAB_STORAGE_DIGEST_SQL
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from api.alert_models import (
    _ALERT_SEVERITIES,
    _ALERT_STATUSES,
    _ALERT_TYPES,
    AlertCreateRequest,
    AlertSummary,
    CaseEntry,
    CaseRecord,
    InvestigatedAlert,
    _row_to_alert,
)

# CommandStore تُستورَد مباشرةً من وحدتها الحقيقيّة (نفس الرمز الذي كان main يستورده).
from api.command_store import CommandStore
from api.farm_scope import (
    ON_VISIBLE_ALERT,
    on_visible_field,
    refuse_ungranted_field,
    refuse_ungranted_row,
)
from api.idempotency import _idem_key, _idempotent, model_digest
from api.platform_runtime import (
    _assert_field_in_tenant,
    _clamp_list_window,
    _db_unavailable,
    _emit_domain_event,
    _log_alert_deliveries,
    get_pool,
    require_permission,
    tenant_connection,
)

_investigations = import_module("services.field-management-service.field_commands.investigations")
router = APIRouter()

_ALERT_FIELD = "SELECT field_id FROM alerts WHERE alert_id = $1"
_NO_ALERT = "التنبيه غير موجود ضمن هذا المستأجِر"


@router.get("/api/v1/alerts", response_model=list[AlertSummary | InvestigatedAlert])
async def list_alerts(
    status: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1),
    offset: int | None = Query(default=None, ge=0),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
    investigation_for: str | None = None,
    response: Response = None,
):
    """تنبيهات المستأجِر (الأحدث أولاً) — مُرشَّحة بالمستأجِر (RLS) + حالة/خطورة اختياريّة.

    تُتحقَّق قيم الترشيح (422 على قيمة غير معروفة) قبل الاستعلام. مُرقَّمة (limit/offset)
    بسقف أمان يمنع over-fetch على قائمة غير محدودة — الافتراضيّ أحدث 100. 503 عند تعذّر القاعدة.
    """
    if investigation_for is not None:
        _require_case_access(user)
        if response is not None:
            response.headers["Cache-Control"] = "private, no-store"
        if not 1 <= len(investigation_for.strip()) <= 50:
            raise HTTPException(422, "invalid_alert_id")
    if status is not None and status not in _ALERT_STATUSES:
        raise HTTPException(status_code=422, detail="حالة تنبيه غير معروفة")
    if severity is not None and severity not in _ALERT_SEVERITIES:
        raise HTTPException(status_code=422, detail="درجة خطورة غير معروفة")
    lim, off = _clamp_list_window(limit, offset)
    conds = ["tenant_id = $1::uuid", ON_VISIBLE_ALERT]
    args: list = [str(user.tenant_id)]
    if status is not None:
        args.append(status)
        conds.append(f"status = ${len(args)}")
    if severity is not None:
        args.append(severity)
        conds.append(f"severity = ${len(args)}")
    if investigation_for is not None:
        args.append(investigation_for)
        conds.append(f"alert_id = ${len(args)}")
    where = " AND ".join(conds)
    args.append(lim)
    limit_ph = f"${len(args)}"
    args.append(off)
    offset_ph = f"${len(args)}"
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                "SELECT alert_id, field_id, alert_type, severity, title_ar, "
                "message_ar, status, created_at "
                f"FROM alerts WHERE {where} ORDER BY created_at DESC, alert_id ASC "
                f"LIMIT {limit_ph} OFFSET {offset_ph}",
                *args,
            )
            if investigation_for is not None and rows:
                return [
                    InvestigatedAlert(
                        **_row_to_alert(rows[0]).model_dump(),
                        investigation=await _case_history(
                            conn, user, investigation_for, rows[0]["field_id"]
                        ),
                    )
                ]
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة التنبيهات", e) from e
    return [_row_to_alert(r) for r in rows]


@router.post("/api/v1/alerts", status_code=201, response_model=AlertSummary)
async def create_alert(
    req: AlertCreateRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
):
    """ينشئ تنبيهاً زراعيّاً للمستأجِر — يُخزَّن فعليّاً ضمن سياق المستأجِر (RLS).

    يتحقّق من النوع والخطورة (422)، ويؤكّد أنّ الحقل (إن مُرِّر) يخصّ المستأجِر
    (404) قبل الإدراج، ثمّ يردّ التنبيه المُنشأ. idempotent: Idempotency-Key
    (UUID) يمنع تكرار الإنشاء عند إعادة الموبايل (offline).
    """
    import uuid as _uuid

    if req.alert_type not in _ALERT_TYPES:
        raise HTTPException(status_code=422, detail="نوع تنبيه غير معروف")
    if req.severity not in _ALERT_SEVERITIES:
        raise HTTPException(status_code=422, detail="درجة خطورة غير معروفة")
    alert_id = "alr_" + _uuid.uuid4().hex[:12]
    try:
        async with tenant_connection(user) as conn:
            missing = req.field_id and "الحقل غير موجود ضمن هذا المستأجِر"
            await refuse_ungranted_field(conn, user, req.field_id, missing)

            async def _work():
                if req.field_id is not None:
                    await _assert_field_in_tenant(conn, req.field_id)
                await conn.execute(
                    """INSERT INTO alerts
                        (alert_id, tenant_id, field_id, alert_type, severity,
                         title_ar, message_ar, status)
                       VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, 'active')""",
                    alert_id,
                    str(user.tenant_id),
                    req.field_id,
                    req.alert_type,
                    req.severity,
                    req.title_ar,
                    req.message_ar,
                )
                created = AlertSummary(
                    alert_id=alert_id,
                    field_id=req.field_id,
                    alert_type=req.alert_type,
                    severity=req.severity,
                    title_ar=req.title_ar,
                    message_ar=req.message_ar,
                    status="active",
                )
                # تسجيل قنوات التسليم المقصودة (بلا إرسال فعليّ) — غير كاسر.
                await _log_alert_deliveries(conn, user, created)
                # حدث إنشاء التنبيه (تفاعليّ): يستهلكه وكيل الإشعارات للبثّ الفوريّ بدل
                # المسح الدوريّ. نفس معاملة الكتابة (outbox) — فشل الإصدار لا يكسر الحفظ.
                await _emit_domain_event(
                    conn,
                    user,
                    "ALERT_CREATED",
                    "alert",
                    alert_id,
                    {
                        "severity": req.severity,
                        "alert_type": req.alert_type,
                        "field_id": req.field_id,
                    },
                )
                # Canonical Field State: تنبيه على حقل قد يعكس تبدّل قراره ⇒ أعِد حساب
                # الإسقاط وأصدِر field.state_changed إن تبدّلت الصلاحيّة (نفس نمط الموسم،
                # نفس معاملة الكتابة). التنبيهات تمرّ عبر مصدر الحقيقة الواحد.
                if req.field_id is not None:
                    from api.field_state_projection import recompute_field_state

                    _fs = await recompute_field_state(conn, req.field_id)
                    if _fs["changed"]:
                        await _emit_domain_event(
                            conn,
                            user,
                            "FIELD_STATE_CHANGED",
                            "field",
                            req.field_id,
                            {
                                "validity": _fs["state"]["validity"],
                                "execution_mode": _fs["state"]["execution_mode"],
                                "trigger": "alert.created",
                            },
                        )
                # نُعيد JSON (model_dump) ليُخزَّن كنتيجة أمر idempotent ويُعاد حرفيّاً
                # عند الإعادة (مع حفظ alert_id الأصليّ) — response_model يتحقّق منه.
                return created.model_dump()

            # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
            if idem:
                result = await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="alert.create",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"field_id": req.field_id, "alert_id": alert_id},
                    request_digest=model_digest(req),
                )
            else:
                result = await _work()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق لا 500
        raise _db_unavailable("حفظ التنبيه", e) from e
    return result


@router.patch(
    "/api/v1/alerts/{alert_id}/acknowledge", response_model=AlertSummary | InvestigatedAlert
)
async def acknowledge_alert(
    alert_id: str,
    user: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
    investigation: CaseEntry | None = None,
    response: Response = None,
):
    """يُقِرّ تنبيهاً (status='acknowledged') للمستأجِر — مُرشَّح بالمستأجِر (RLS).

    404 لو التنبيه ليس ضمن المستأجِر؛ 503 عند تعذّر القاعدة.
    """
    try:
        async with tenant_connection(user) as conn:
            await refuse_ungranted_row(conn, user, _ALERT_FIELD, alert_id, _NO_ALERT)
            if investigation is not None:
                if response is not None:
                    response.headers["Cache-Control"] = "private, no-store"
                records = await _record_case(conn, user, alert_id, investigation)
            row = await conn.fetchrow(
                "WITH prev AS (SELECT status FROM alerts WHERE alert_id = $1 FOR UPDATE) "
                "UPDATE alerts a SET status = CASE WHEN prev.status='resolved' THEN 'resolved' ELSE 'acknowledged' END FROM prev WHERE a.alert_id = $1 "
                "RETURNING a.alert_id, a.field_id, a.alert_type, a.severity, a.title_ar, "
                "a.message_ar, a.status, a.created_at, prev.status AS previous_status",
                alert_id,
            )
            # حدث الإقرار (تفاعليّ): يُمكّن المستهلكين من تتبّع دورة حياة التنبيه.
            # داخل المعاملة وفقط عند وجود الصفّ (مرشَّح بالمستأجِر عبر RLS)، وعند **انتقالٍ**
            # فعليّ إلى acknowledged فقط: إعادةُ الإقرار لا تُصدِر حدثاً ثانياً
            # (OUTBOX-EVENT-INTEGRITY-01 أزال إخمادَ التكرار باليوم؛ الهويّةُ هنا الانتقال).
            if row is not None:
                if row["previous_status"] == "resolved":
                    return (
                        InvestigatedAlert(**_row_to_alert(row).model_dump(), investigation=records)
                        if investigation is not None
                        else _row_to_alert(row)
                    )
                if row["previous_status"] != "acknowledged":
                    await _emit_domain_event(
                        conn,
                        user,
                        "ALERT_ACKNOWLEDGED",
                        "alert",
                        alert_id,
                        {"field_id": row["field_id"], "severity": row["severity"]},
                    )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("إقرار التنبيه", e) from e
    if row is None:
        raise HTTPException(status_code=404, detail=_NO_ALERT)
    if investigation is not None:
        return InvestigatedAlert(**_row_to_alert(row).model_dump(), investigation=records)
    return _row_to_alert(row)


def _require_case_access(user):
    if user.role != UserRole.OWNER or not has_permission(user, Permission.DOCUMENT_VIEW):
        raise HTTPException(403, "alert_investigation_owner_required")


async def _case_history(conn, user, alert_id, field_id):
    """The caller supplies the field of the visible parent alert, never a request field."""
    _require_case_access(user)
    tenant = str(user.tenant_id)
    events = await _investigations.history(conn, tenant, alert_id)
    if not events:
        return []
    # Resolve all four possible references in one scoped statement. Keep the
    # storage digest private and hold matching documents through the review.
    docs = await conn.fetch(
        f"""SELECT d.doc_id, d.version, {LAB_STORAGE_DIGEST_SQL} AS digest
            FROM documents d
            WHERE d.tenant_id=$1::uuid AND d.doc_id=ANY($2::varchar[])
              AND d.field_id IS NOT DISTINCT FROM $3::varchar
              AND {on_visible_field("d.field_id")} FOR SHARE""",
        tenant,
        [e["doc_id"] for e in events],
        field_id,
    )
    current = {(d["doc_id"], d["version"], d["digest"]) for d in docs}
    result = []
    for event in events:
        row = dict(event)
        reference = (row["doc_id"], row["doc_version"], row.pop("reference_digest"))
        result.append(CaseRecord(**row, reference_current=reference in current))
    return result


async def _record_case(conn, user, alert_id, entry):
    """Serialize per alert. Replay the same event, refuse altered or stale commands."""
    _require_case_access(user)
    tenant, actor = str(user.tenant_id), str(user.user_id)
    alert = await conn.fetchrow(
        f"""SELECT field_id FROM alerts
        WHERE tenant_id=$1::uuid AND alert_id=$2 AND {ON_VISIBLE_ALERT} FOR UPDATE""",
        tenant,
        alert_id,
    )
    if alert is None:
        raise HTTPException(404, "alert_not_found")
    prior = await _case_history(conn, user, alert_id, alert["field_id"])
    for old in prior:
        if old.event_id == entry.event_id:
            if (
                old.actor_id != actor
                or old.model_dump(include=set(CaseEntry.model_fields)) != entry.model_dump()
            ):
                raise HTTPException(409, "alert_investigation_event_conflict")
            return prior
    revision = len(prior)
    actions = ({"open"}, {"confirm", "dismiss"}, {"appeal"}, {"uphold", "reverse"})
    if revision != entry.expected_revision or entry.action not in actions[revision]:
        raise HTTPException(409, "alert_investigation_transition")
    if revision in (1, 3):
        if any(r.actor_id == actor for r in prior):
            raise HTTPException(403, "alert_investigation_independent_review_required")
        if not all(r.reference_current for r in prior):
            raise HTTPException(409, "alert_investigation_stale_evidence")
    digest = await conn.fetchval(
        f"""SELECT {LAB_STORAGE_DIGEST_SQL} FROM documents
        WHERE tenant_id=$1::uuid AND doc_id=$2 AND version=$3
        AND field_id IS NOT DISTINCT FROM $4::varchar
        AND {on_visible_field("documents.field_id")} AND storage_ref ~ '[^[:space:]]'
        FOR SHARE""",
        tenant,
        entry.doc_id,
        entry.doc_version,
        alert["field_id"],
    )
    if not digest:
        raise HTTPException(422, "alert_investigation_document_unavailable")
    await _investigations.append(
        conn,
        tenant=tenant,
        alert_id=alert_id,
        event_id=entry.event_id,
        revision=revision + 1,
        actor=actor,
        action=entry.action,
        note=entry.note,
        doc_id=entry.doc_id,
        doc_version=entry.doc_version,
        digest=digest,
    )
    return await _case_history(conn, user, alert_id, alert["field_id"])
