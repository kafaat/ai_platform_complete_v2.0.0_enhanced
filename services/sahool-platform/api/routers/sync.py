"""api/routers/sync.py — مزامنة العمليّات (Offline Sync)
=====================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدالّة حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/الثوابت) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا. رموز ``core.offline_first`` (OperationKind/SyncStatus/
record_operation_offline/apply_supersession) تُستورَد مباشرةً من وحدتها (نفس
الرموز التي كان main يستوردها — نُقل استيرادها هنا لإزالة F401 من main بعد النقل).
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from core.offline_first import (
    OperationKind,
    SyncStatus,
    apply_supersession,
    record_operation_offline,
)
from fastapi import APIRouter, Depends, HTTPException

from api import farm_scope, platform_runtime
from api.api_models import SyncBatchRequest, refuse_unbound_advice
from api.offline_pending_db import same_operation, stored_operations
from api.offline_sync_contracts import (
    build_sync_manifest,
    normalize_offline_operation,
    summarize_sync_status,
)
from api.offline_sync_db import FIELD_UPDATE_KIND
from api.platform_runtime import (
    _OFFLINE_QUEUE,
    _db_unavailable,
    get_current_user,
    tenant_connection,
)
from api.sync_delta import filter_since, newest_cursor
from shared.ai.advice_audit_receipt import BATCH_TOO_LARGE, UNBOUND_ADVICE, domain_room

router = APIRouter()

_TRUTHY = {"1", "true", "yes", "on"}

# صلاحية كلّ نوع عمليّة = صلاحية المسار المباشر الأقلّ امتيازاً الذي يُنفّذها؛ فلا تمنح
# المزامنة أكثر ممّا يمنحه المسار نفسه. None = المسار مفتوح لأيّ مستخدم مُصادَق.
# كان field.update يُطبَّق لأيّ دور (VIEWER/WORKER) متجاوزاً FIELD_EDIT (تدقيق T5).
# نوعٌ غائب عن الجدول يُرفَض (fail-closed) — ويحرس اكتمالَه اختبار الوحدة.
SYNC_KIND_PERMISSIONS: dict[str, Permission | None] = {
    FIELD_UPDATE_KIND: Permission.FIELD_EDIT,  # PATCH /api/v1/fields/{id}
    OperationKind.OBSERVATION_CREATE.value: Permission.OBSERVATION_RECORD,
    OperationKind.ACTIVITY_COMPLETE.value: Permission.ACTIVITY_EXECUTE,
    OperationKind.ACTIVITY_SKIP.value: Permission.ACTIVITY_SKIP,
    OperationKind.RECOMMENDATION_REQUEST.value: Permission.RECOMMENDATION_REQUEST,
    # No direct route remains (POST /calibration/{region}/evidence was retired with #1766);
    # like /outcome/measure it stays open to any authenticated user.
    OperationKind.CALIBRATION_RECORD.value: None,
    OperationKind.TASK_UPDATE.value: Permission.FIELD_EDIT,  # PATCH /api/v1/tasks/{id}
    OperationKind.DECISION_RECORD.value: Permission.RECOMMENDATION_REQUEST,
    OperationKind.OUTCOME_RECORD.value: None,  # POST /api/v1/outcome/measure
    OperationKind.IRRIGATION_PLAN.value: None,  # POST /api/v1/irrigation-plan
    OperationKind.HARVEST_LOT_CREATE.value: Permission.FIELD_EDIT,
    OperationKind.RECOMMENDATION_OUTCOME.value: Permission.RECOMMENDATION_REQUEST,
    OperationKind.SOIL_LAB_TEST.value: Permission.FIELD_EDIT,  # POST /api/v1/lab/soil-results
    OperationKind.PHOTO_UPLOAD.value: Permission.OBSERVATION_RECORD,
}

_DENIED = object()

# The id of the sent operation already names another one: made by somebody else, or with other
# content. It is not carried out and not kept; the client sends it again under an id of its own.
OP_ID_TAKEN = "op_id_taken"


def sync_op_allowed(user: UserSchema, kind: str) -> bool:
    """هل يملك المستخدم صلاحية تطبيق/تدوين هذا النوع عبر المزامنة؟ (نقيّة، fail-closed)."""
    required = SYNC_KIND_PERMISSIONS.get(kind, _DENIED)
    if required is _DENIED:
        return False
    return required is None or has_permission(user, required)


def _delta_sync_enabled() -> bool:
    """هل المزامنة التفاضليّة مُفعَّلة؟ (مُطفأة افتراضاً — إغلاق مرن).

    عند الإطفاء: يُتجاهَل ``since`` تماماً ويبقى السلوك الحاليّ (full replay)
    بايتاً ببايت — صفر كسر على العقد القائم.
    """
    return os.getenv("FEATURE_DELTA_SYNC", "").strip().lower() in _TRUTHY


@router.get("/api/v1/sync/manifest")
async def sync_manifest(user: UserSchema = Depends(get_current_user)):
    """عقد مزامنة machine-readable للويب والموبايل.

    يثبّت أسماء العمليات، سياسة التعارض، وحقول operation-id المقبولة حتى لا تبقى
    المزامنة منطقاً مخفياً داخل العميل.
    """
    return build_sync_manifest()


@router.get("/api/v1/sync/status")
async def sync_status(user: UserSchema = Depends(get_current_user)):
    """حالة طابور المزامنة للمستأجر الحالي دون كشف بيانات العمليات.

    تستخدم الذاكرة دائماً، وتضيف pending durable من Postgres عند توفره.
    """
    durable_pending = None
    whose = farm_scope.counted_for(user)
    if platform_runtime._DB_POOL is not None:
        try:
            from api.offline_pending_db import fetch_pending

            async with tenant_connection(user) as conn:
                rows = await fetch_pending(conn, limit=5000)
                durable_pending = sum(whose in (None, row["user_id"]) for row in rows)
        except Exception as exc:  # noqa: BLE001 — حالة status لا تكسر التطبيق
            logging.warning("sync status: durable pending check failed: %s", exc)
    return summarize_sync_status(
        queued=_OFFLINE_QUEUE.total_pending(user.tenant_id, whose),
        queue_size=_OFFLINE_QUEUE.queue_size(user.tenant_id, whose),
        durable_pending=durable_pending,
    )


@router.post("/api/v1/sync")
async def sync(
    req: SyncBatchRequest,
    user: UserSchema = Depends(get_current_user),
    since: str | None = None,
):
    """دفعة عمليات من العميل offline-first.

    العميل أنشأ ops محلّياً، يرسلها هنا حين يعود الاتصال.
    لكلّ عملية: تُكتب للقاعدة فعليّاً (idempotent على op_id)، ثم تُسجَّل النتيجة.

    fail-safe: لو فشلت كتابة عملية، تبقى في الـqueue للمحاولة لاحقاً (لا نُعلن
    نجاحاً زائفاً). إن لم تكن القاعدة مفعّلة (DATABASE_URL غير مضبوط) تبقى الكلّ
    في الـqueue.

    مزامنة تفاضليّة (Delta-Sync) — خلف ``FEATURE_DELTA_SYNC`` (إغلاق مرن):
      • العلم مُطفأ ⇒ ``since`` يُتجاهَل تماماً والسلوك الحاليّ (full replay).
      • العلم مُفعَّل و``since`` مُمرَّر ⇒ تُرشَّح عمليّات هذا الطلب بـ``filter_since``
        فلا تُسجَّل/تُثبَّت إلّا الأحدث من cursor العميل (إقصاء ما استلمه سابقاً)
        ⇒ توفير نطاق. cursor فاسد ⇒ ارتداد آمن لـfull (لا فقدان عمليّات).
      • الاستجابة تُرفِق ``cursor`` (أحدث طابع لِيُرسله العميل تالياً) و
        ``delta_applied`` (هل طُبّق الترشيح فعلاً). stateless: لا جدول/migration.
    """
    # Tenant isolation is authoritative from the authenticated user/JWT.
    # req.tenant_id is retained only as a deprecated legacy compatibility field;
    # if present it must match, but clients no longer need to send it.
    tenant_id = user.tenant_id
    if req.tenant_id is not None and req.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="Tenant mismatch")

    # ٠) مزامنة تفاضليّة اختياريّة: خلف العلم وبتمرير since فقط نرشّح عمليّات الطلب
    #    لِما هو أحدث من cursor العميل (filter_since نقيّ: cursor فاسد ⇒ full).
    #    خارج هذا الشرط: incoming_ops = req.operations حرفيّاً (السلوك الحاليّ).
    delta_applied = False
    incoming_ops = req.operations
    if _delta_sync_enabled() and since is not None:
        incoming_ops = filter_since(req.operations, since)
        delta_applied = True

    # ١) نُسجّل عمليّات هذا الطلب في الـqueue. نوع غير معروف ⇒ 400 صريح (لا 500):
    #    OperationKind(قيمة مجهولة) يرفع ValueError، فنتحقّق قبل الإدخال.
    #    استثناء: شريحة التوزيع field.update (FIELD_UPDATE_KIND) ليست قيمة في
    #    OperationKind (تُطبَّق فعليّاً لا تُدوَّن فقط) — نمرّرها كسلسلة كما هي ليلتقطها
    #    التوزيع (dispatch_decision) في خطوة الإثبات. PendingOperation/persist يقرآن
    #    op.kind نصّاً بأمان (hasattr(.,"value")) فلا كسر بنمرير سلسلة.
    op_ids = []
    # عمليّات رُفضت لنقص الصلاحية: لا تدخل الطابور أصلاً (فلا تُطبَّق لاحقاً تحت طلب
    # مستخدمٍ آخر)، وتُعلَن لكلّ عمليّة في op_status بدل رفض الدفعة كلّها.
    forbidden_status: dict[str, str] = {}
    queue_full_status: dict[str, str] = {}
    replayed_status: dict[str, str] = {}
    submitted = []
    taken_status: dict[str, str] = {}
    advice_status: dict[str, str] = {}
    too_large_status: dict[str, str] = {}
    try:
        incoming = [normalize_offline_operation(raw_op) for raw_op in incoming_ops]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    # The answer has one status for each id, so one id cannot name two operations of a batch.
    named: dict[str, tuple] = {}
    for sent in incoming:
        what = (user.user_id, sent["kind"], sent["payload"])
        first = named.setdefault(sent["op_id"], what) if sent["op_id"] else what
        if first is not what and not same_operation(first, what):
            raise HTTPException(400, detail="one offline operation id names two operations")
    # نطاق المزارع يُسأل قبل إدخال أيّ عمليّة؛ إن تعذّر ⇒ 503 والعمليّات تبقى عند العميل.
    try:
        off_farm = await farm_scope.refused_sync(
            user, [(o["kind"], o["payload"]) for o in incoming]
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("المزامنة", exc) from exc
    # LEGACY_OK: the queue in memory does not outlive a restart, so the ids already used are read
    # as stored, before anything is queued.
    stored: dict[str, dict] = {}
    if named and platform_runtime._DB_POOL is not None:
        try:
            async with tenant_connection(user) as conn:
                stored = await stored_operations(conn, sorted(named))
        except Exception as exc:  # noqa: BLE001
            raise _db_unavailable("المزامنة", exc) from exc
    denied = [
        off or not sync_op_allowed(user, one["kind"])
        for one, off in zip(incoming, off_farm, strict=True)
    ]
    # Before the loop, which must not wait between looking an id up and keeping its operation.
    refusals = await _advice_refusals(incoming_ops, incoming, denied)
    for normalized, not_granted, not_allowed, refusal in zip(
        incoming, off_farm, denied, refusals, strict=True
    ):
        raw_kind = normalized["kind"]
        if not_allowed:
            denied_id = normalized.get("op_id") or str(uuid.uuid4())
            from core.tenant_audit import AUDIT

            AUDIT.record(
                "permission",
                user_id=str(user.user_id),
                tenant_id=str(tenant_id),
                action=f"sync:{raw_kind}",
                reason_ar=f"عمليّة المزامنة '{raw_kind}' على حقل خارج مزارع المستخدم"
                if not_granted
                else f"الدور '{user.role.value}' لا يملك صلاحية عمليّة المزامنة '{raw_kind}'",
            )
            forbidden_status[denied_id] = "forbidden"
            op_ids.append(denied_id)
            continue
        if raw_kind == FIELD_UPDATE_KIND:
            kind = FIELD_UPDATE_KIND  # سلسلة منقّطة — تُوزَّع لمسار التطبيق الفعليّ
        else:
            kind = OperationKind(raw_kind)

        if normalized.get("op_id"):
            existing = _OFFLINE_QUEUE.find_operation(tenant_id, normalized["op_id"])
            what = (user.user_id, kind, normalized["payload"])
            known = stored.get(normalized["op_id"])
            if (known and not same_operation(known["operation"], what)) or (
                existing is not None
                and not same_operation((existing.user_id, existing.kind, existing.payload), what)
            ):
                op_ids.append(normalized["op_id"])
                taken_status[normalized["op_id"]] = OP_ID_TAKEN
                continue
            if existing is None and known and known["synced"]:
                op_ids.append(normalized["op_id"])
                replayed_status[normalized["op_id"]] = "synced"
                continue
            if existing is not None:
                if existing.status == SyncStatus.QUEUED:
                    # إعادة إرسال idempotent لعمليّة ما تزال معلّقة: لا نكرّر الإدراج ولا نُعلّمها
                    # queue_full بل نتركها تأخذ نتيجتها الفعليّة من دفعة التصريف.
                    op_ids.append(existing.op_id)
                    submitted.append(existing)
                    continue
                if existing.status == SyncStatus.SUPERSEDED:
                    # Retrying a replaced observation must never erase its correction.
                    op_ids.append(existing.op_id)
                    replayed_status[existing.op_id] = "superseded"
                    continue
                if existing.status == SyncStatus.SYNCED:
                    op_ids.append(existing.op_id)
                    replayed_status[existing.op_id] = "synced"
                    continue
                if existing.status == SyncStatus.FAILED:
                    op_ids.append(existing.op_id)
                    replayed_status[existing.op_id] = "failed"
                    continue
                if existing.status == SyncStatus.CONFLICTED:
                    op_ids.append(existing.op_id)
                    replayed_status[existing.op_id] = "conflict"
                    continue

        if refusal is not None:
            refused_id = normalized.get("op_id") or str(uuid.uuid4())
            refused = advice_status if refusal == UNBOUND_ADVICE else too_large_status
            refused[refused_id] = refusal
            op_ids.append(refused_id)
            continue

        op = record_operation_offline(
            _OFFLINE_QUEUE,
            tenant_id=tenant_id,
            user_id=user.user_id,
            kind=kind,
            payload=normalized["payload"],
            client_device_id=normalized.get("device_id"),
        )
        # Preserve stable mobile operation ID when supplied. This closes the cross-request
        # idempotency gap for offline retries after weak connectivity; legacy clients that
        # omit it keep the old server-generated behavior.
        if normalized.get("op_id"):
            op.op_id = normalized["op_id"]
        op_ids.append(op.op_id)
        submitted.append(op)
        if op.status == SyncStatus.FAILED:
            queue_full_status[op.op_id] = "queue_full"

    # ٢) supersession أوّلاً (لا نُثبّت عمليّات قديمة حلّت محلّها أحدث منها)
    superseded = apply_supersession(_OFFLINE_QUEUE, tenant_id)

    # ٣) نأخذ الدفعة الفعليّة من رأس الـqueue (FIFO، QUEUED فقط) — نفس ما كان
    #     sync_cycle سيعالجه — لنُثبّت بالضبط ما نعالج (إصلاح: كانت الكتابة تخصّ
    #     عمليّات هذا الطلب فقط بينما الـqueue قد يحوي أقدم، فتُعلَّم FAILED بلا رجعة).
    #     حتّى عند امتلاء الطابور ورفض العمليّات الواردة، نواصل تصريف العمليّات
    #     المقبولة سلفاً كي لا يتجمّد الطابور الممتلئ بلا مخرج.
    #     وبنطاق المزارع ينتظر تعديلُ الحقل صاحبَه (``farm_scope.syncs_with``).
    waiting = _OFFLINE_QUEUE.peek_pending(tenant_id, limit=_OFFLINE_QUEUE.max_per_tenant)
    waiting = [op for op in farm_scope.own_first(user, waiting) if op.op_id not in forbidden_status]
    batch = [op for op in waiting if farm_scope.syncs_with(user, op)][: max(len(incoming_ops), 1)]

    # ٤) نُثبّت كلّ عمليّة في الدفعة بمتانة ضمن سياق RLS. الناجح ⇒ SYNCED؛ الفاشل
    #    يبقى QUEUED (لا FAILED) ليُعاد في الدورة التالية (peek_pending يُرجع QUEUED
    #    فقط). إن لم تكن القاعدة مفعّلة، تبقى الكلّ QUEUED.
    started = datetime.now(UTC)
    synced = 0
    pending_retry = 0
    applied = 0
    # حالة لكلّ عمليّة (op_id → applied/conflict/synced/queued/forbidden/queue_full) لتعرفها الواجهة وتحسم
    # تعارض field.update (409) محلّياً بدل تخمين عامّ من العدّادات الكلّيّة.
    op_status: dict[str, str] = {
        **{op.op_id: "superseded" for op in submitted if op.status == SyncStatus.SUPERSEDED},
        **forbidden_status,
        **queue_full_status,
        **replayed_status,
        **advice_status,
        **too_large_status,
    }
    unkept = len(advice_status) + len(too_large_status)
    forbidden = len(forbidden_status)
    queue_full = len(queue_full_status)
    if platform_runtime._DB_POOL is not None:
        from api.offline_pending_db import (
            FIELD_UPDATE_CONFLICT_CODE,
            claim_pending,
            enqueue_pending,
            get_pending_status,
            mark_failed,
            mark_processed,
        )
        from api.offline_sync_db import (
            apply_field_update,
            dispatch_decision,
            persist_synced_operation,
        )

        committed_marks: list[tuple[str, SyncStatus]] = []
        async with tenant_connection(user) as conn:
            # إدامة الطابور المعلّق أوّلاً: تنجو العمليّات من إعادة تشغيل العمليّة
            # حتّى لو فشلت مزامنتها الآن (idempotent على op_id ⇒ لا تكرار).
            kept: set[str] = set()
            for op in batch:
                try:
                    async with conn.transaction():  # savepoint
                        await enqueue_pending(conn, op=op, tenant_id=tenant_id)
                    kept.add(op.op_id)
                except Exception as exc:  # noqa: BLE001 — fail-safe: الذاكريّ يبقى مرجعاً
                    logging.warning("sync: pending enqueue failed for %s: %s", op.op_id, exc)
            # The insert leaves an id that is in use alone: one taken since the first question, or
            # by another tenant, whose row cannot be read here.
            try:
                owners = await stored_operations(conn, sorted(kept)) if kept else {}
            except Exception as exc:  # noqa: BLE001 — they stay queued and are asked about again
                raise _db_unavailable("المزامنة", exc) from exc
            for op in batch:
                if op.op_id in kept and (
                    op.op_id not in owners
                    or not same_operation(
                        owners[op.op_id]["operation"], (op.user_id, op.kind, op.payload)
                    )
                ):
                    # LEGACY_OK: not kept in memory either, the id is the other operation's.
                    _OFFLINE_QUEUE.discard(tenant_id, op)
                    op_status[op.op_id] = OP_ID_TAKEN
                    continue
                # مطالبة ذرّيّة pending→processing: عامل واحد فقط يفوز بالصفّ (حارس
                # تنفيذ مزدوج عند تزامن مزامنتَين على العمليّة نفسها). فشل المطالبة
                # (صفّ مُطالَب سلفاً/نهائيّ processed·failed/لم يُدَم بعد) ⇒ نتخطّى الأثر
                # الجانبيّ الدائم ونُبقيها QUEUED لإعادة المحاولة (fail-safe: لا إسقاط
                # ولا تطبيق مزدوج). تعذّر المطالبة نفسه (خطأ قاعدة) ⇒ لا تنفيذ
                # أيضاً: تُحسَم الحالة من الصفّ الدائم، وإلّا تبقى QUEUED.
                try:
                    async with conn.transaction():  # savepoint
                        claimed = await claim_pending(conn, op_id=op.op_id)
                except Exception as exc:  # noqa: BLE001 — fail-closed: تعذّر المطالبة ⇒ لا تنفيذ أعمى
                    logging.warning("sync: claim failed for %s: %s", op.op_id, exc)
                    claimed = False
                if not claimed:
                    durable_status: str | None = None
                    try:
                        async with conn.transaction():  # savepoint
                            durable_status = await get_pending_status(conn, op_id=op.op_id)
                    except Exception as exc:  # noqa: BLE001 — fail-safe: تعذّر القراءة ⇒ تبقى معلّقة
                        logging.warning("sync: status lookup failed for %s: %s", op.op_id, exc)
                    resolved = _resolve_unclaimed_op(tenant_id, op.op_id, durable_status)
                    op_status[op.op_id] = resolved
                    if resolved == "queued":
                        pending_retry += 1
                    continue
                try:
                    # التوزيع (dispatch): field.update يُطبَّق فعليّاً ويُدوَّن إيصاله في
                    # savepoint واحد (وحدة ذرّيّة: فشل الإيصال يتراجع عن تعديل الحقل).
                    if dispatch_decision(op.kind) == "apply":
                        async with conn.transaction():  # savepoint واحد للتطبيق + الإيصال
                            outcome = await apply_field_update(conn, op=op, tenant_id=tenant_id)
                            if outcome == "conflict":
                                # تسوية المطالبة في المعاملة نفسها، مع حفظ سبب التعارض للإعادة.
                                await mark_failed(
                                    conn,
                                    op_id=op.op_id,
                                    error=FIELD_UPDATE_CONFLICT_CODE,
                                    max_attempts=1,
                                )
                            else:
                                await persist_synced_operation(conn, op=op, tenant_id=tenant_id)
                        if outcome == "conflict":
                            # سلطة الخادم: الإصدار القديم لا يطابق ⇒ 409. لا كتابة فوقيّة
                            # صامتة. نُعلّمها CONFLICTED بعد نجاح تثبيت المعاملة.
                            committed_marks.append((op.op_id, SyncStatus.CONFLICTED))
                            op_status[op.op_id] = "conflict"
                            continue
                        op_status[op.op_id] = "applied"
                        applied += 1
                    else:
                        async with conn.transaction():  # savepoint لكلّ عمليّة
                            await persist_synced_operation(conn, op=op, tenant_id=tenant_id)
                        op_status[op.op_id] = "synced"
                    committed_marks.append((op.op_id, SyncStatus.SYNCED))
                    # طابور الإدامة: تُعلَّم processed (best-effort ضمن savepoint).
                    try:
                        async with conn.transaction():
                            await mark_processed(conn, op_id=op.op_id)
                    except Exception as exc2:  # noqa: BLE001 — لا يُفشِل المزامنة
                        logging.warning("sync: mark_processed failed for %s: %s", op.op_id, exc2)
                    synced += 1
                except Exception as exc:  # noqa: BLE001 — تبقى QUEUED لإعادة المحاولة
                    _OFFLINE_QUEUE.mark_status(
                        tenant_id, op.op_id, SyncStatus.QUEUED, error=str(exc)[:200]
                    )
                    op_status[op.op_id] = "queued"
                    try:
                        async with conn.transaction():
                            await mark_failed(conn, op_id=op.op_id, error=str(exc))
                    except Exception:  # noqa: BLE001 — تدوين أفضل-جهد فقط
                        pass
                    pending_retry += 1
                    logging.warning("sync: persist failed for op %s: %s", op.op_id, exc)
        # نُطبّق حالات SYNCED/CONFLICTED على الطابور الذاكريّ فقط بعد نجاح commit المعاملة الخارجيّة،
        # حتّى لا يُعلَن عن نجاح كاذب عند تراجع commit.
        for marked_op_id, marked_status in committed_marks:
            _OFFLINE_QUEUE.mark_status(tenant_id, marked_op_id, marked_status)
    else:
        pending_retry = len(batch)
        for op in batch:
            op_status[op.op_id] = "queued"
        logging.warning(
            "sync: DATABASE_URL غير مضبوط — بقيت %d عمليّة QUEUED لإعادة المحاولة", pending_retry
        )

    conflicted = sum(status == "conflict" for status in op_status.values())
    # Last: the operation that owns the id may have been carried out in this same request.
    op_status.update(taken_status)
    taken = sum(status == OP_ID_TAKEN for status in op_status.values())
    duration_ms = round((datetime.now(UTC) - started).total_seconds() * 1000, 2)
    if not batch and not forbidden and not queue_full and replayed_status:
        if all(v == "synced" for v in replayed_status.values()):
            reason = f"{'⚠️' if taken or unkept else '✅'} عمليّات مُزامَنة مسبقاً (إعادة إرسال)"
        else:
            replayed_failed = sum(1 for v in replayed_status.values() if v == "failed")
            replayed_synced = sum(1 for v in replayed_status.values() if v == "synced")
            parts = []
            replaced = sum(v == "superseded" for v in replayed_status.values())
            if replaced:
                parts.append(f"{replaced} حلّت محلّها عمليّات أحدث")
            if replayed_synced:
                parts.append(f"{replayed_synced} مُزامَنة")
            if conflicted:
                parts.append(f"{conflicted} تعارض (409)")
            if replayed_failed:
                parts.append(f"{replayed_failed} فاشلة")
            reason = f"⚠️ إعادة إرسال منتهية: {'، '.join(parts)}"
    elif not batch and (taken or unkept) and not forbidden and not queue_full:
        reason = "⚠️ لم تُنفَّذ أيّ عمليّة"
    elif not batch and not forbidden and not queue_full:
        reason = "✅ لا عمليّات معلّقة للـsync"
    elif not batch and queue_full and not forbidden:
        reason = f"⚠️ طابور المزامنة ممتلئ: تعذّر قبول {queue_full} عمليّة"
    elif not batch:
        reason = f"⛔ {forbidden} عمليّة مرفوضة لنقص الصلاحية"
    elif not (pending_retry or conflicted or queue_full or taken or unkept):
        reason = f"✅ {synced} عمليّة sync بنجاح"
    else:
        reason = f"⚠️ {synced} sync، {pending_retry} معلّقة لإعادة المحاولة"
        if conflicted:
            reason += f"، {conflicted} تعارض (409) بانتظار حسم العميل"
    if forbidden and batch:
        reason += f"، {forbidden} مرفوضة لنقص الصلاحية (403)"
    if queue_full and (batch or forbidden):
        reason += f"، {queue_full} مرفوضة لامتلاء الطابور"
    if advice_status:
        reason += f"، {len(advice_status)} مرفوضة: تستشهد بنصيحة المستشار، ومسارها قرار محكوم"
    no_room = sum(status == BATCH_TOO_LARGE for status in too_large_status.values())
    if never := len(too_large_status) - no_room:  # no smaller batch would help these
        reason += (
            f"، {never} مرفوضة: أكبر من حدّ العمليّة الواحدة أو متداخلة أكثر ممّا يُفحَص، "
            "فلن تُقبَل كما هي"
        )
    if no_room:
        reason += (
            f"، {no_room} مرفوضة: لم يتّسع لها ما بقي من حدّ الدفعة، فلم تُحفَظ؛ "
            "أعِد إرسال كلّ منها وحدها"
        )
    if taken:
        reason += f"، {taken} بمعرّف مستعمَل لعمليّة أخرى: أعِد إرسالها بمعرّف جديد"
    if superseded:
        reason += f" (+{superseded} مُلغاة بـsupersession)"

    result = {
        "status": "completed",
        "synced": synced,
        # العمليّات غير المُثبّتة تبقى QUEUED لإعادة المحاولة (لا FAILED). نفصل
        # العدّين: failed=الفشل النهائي الفعلي (امتلاء الطابور)، queued=ما سيُعاد.
        "failed": queue_full,
        "queue_full": queue_full,
        "queued": pending_retry,
        # تعارض field.update (سلطة الخادم، 409): عُلِّم CONFLICTED ولم يُكتَب فوقيّاً.
        "conflicted": conflicted,
        # طُبِّق فعليّاً على fields (شريحة field.update). بقيّة الأنواع سجلّ فقط ضمن synced.
        "applied": applied,
        # رُفضت لنقص صلاحية الدور (لم تُدوَّن ولم تُطبَّق) — op_status = "forbidden".
        "forbidden": forbidden,
        # المعرّف لعمليّة أخرى (شخص آخر أو محتوى آخر): لم تُنفَّذ ولم تُحفَظ.
        "op_id_taken": taken,
        # تستشهد بنصيحة (ADR-0055): لم تُدوَّن ولم تُحفَظ؛ السبب في op_status.
        "advice_refused": len(advice_status),
        # أكبر من حدّها أو ممّا بقي للدفعة: لم تُدوَّن ولم تُحفَظ؛ وأيُّهما في op_status.
        "too_large": len(too_large_status),
        "superseded": superseded,
        "duration_ms": duration_ms,
        "reason_ar": reason,
        "op_ids": op_ids,
        # حالة لكلّ عمليّة (applied/conflict/synced/queued/forbidden) — حقل إضافيّ.
        "op_status": op_status,
    }

    # مزامنة تفاضليّة: نُرفِق الـcursor الجديد (أحدث طابع في الدفعة) ليُرسله العميل
    # تالياً، ونُعلِن delta_applied بوضوح. حقول إضافيّة فقط — العقد القائم محفوظ
    # (لا يُرفَق شيء حين العلم مُطفأ ⇒ استجابة مطابقة للسلوك الحاليّ تماماً).
    if delta_applied:
        next_cursor = newest_cursor(batch)
        # ارتداد آمن: إن لم نحسب طابعاً جديداً (دفعة بلا تأريخ) نُعيد cursor العميل
        # كما هو حتى لا يفقد موضعه (لا يُعاد للصفر).
        result["cursor"] = next_cursor if next_cursor is not None else since
        result["delta_applied"] = True

    return result


async def _advice_refusals(sent: list, incoming: list[dict], denied: list[bool]) -> list:
    """Why each operation cannot be kept (``None``: it can), read within one bound for the batch.

    An operation is kept with its payload as sent, so the rule of the direct routes applies to
    it: one that cites advice is not kept. The batch costs what one direct request may, and one
    operation takes at most half of what is left, so a large one does not cost the rest their
    place. One that would be too large in any batch is told apart from one this batch had no
    room for. A skip or a cancel is always kept, and a denied one is not read.
    """
    room = domain_room()
    refusals: list[str | None] = []
    for one, normalized, not_allowed in zip(sent, incoming, denied, strict=True):
        kind, payload = normalized["kind"], normalized["payload"]
        stops = kind == OperationKind.ACTIVITY_SKIP.value or (
            kind == OperationKind.TASK_UPDATE.value and payload.get("status") == "cancelled"
        )
        try:
            await refuse_unbound_advice(one, unless=not_allowed or stops, room=room)
        except HTTPException as exc:
            refusals.append(exc.detail["reason"])
        else:
            refusals.append(None)
    return refusals


def _resolve_unclaimed_op(tenant_id: str, op_id: str, durable_status: str | None) -> str:
    """يحسم حالة عمليّة فشل ``claim_pending`` عليها دون تعليق الطابور.

    إن كانت النتيجة الدائمة نهائيّة (``processed`` أو ``failed`` أو ``conflict``)،
    تُسقَط العمليّة من حالة ``QUEUED`` النشطة في الطابور الذاكريّ وتُعاد حالتها النهائيّة.
    أمّا إن كانت مؤقّتة (``processing`` أو غير متاحة)، فتبقى ``QUEUED`` لإعادة المحاولة.
    """
    if durable_status == "processed":
        _OFFLINE_QUEUE.mark_status(tenant_id, op_id, SyncStatus.SYNCED)
        return "synced"
    if durable_status == "conflict":
        _OFFLINE_QUEUE.mark_status(tenant_id, op_id, SyncStatus.CONFLICTED)
        return "conflict"
    if durable_status == "failed":
        _OFFLINE_QUEUE.mark_status(tenant_id, op_id, SyncStatus.FAILED)
        return "failed"
    _OFFLINE_QUEUE.mark_status(tenant_id, op_id, SyncStatus.QUEUED)
    return "queued"
