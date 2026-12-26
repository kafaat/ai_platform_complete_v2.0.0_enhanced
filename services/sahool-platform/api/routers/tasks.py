"""api/routers/tasks.py — مهامّ الحقل (Tasks / field_tasks)
===============================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: المسارات/الأذونات/المخرجات/الأحداث المُصدَرة/مخطّط OpenAPI
مطابقة تماماً لما كان في ``main.py`` — نُقلت الدالّتان حرفيّاً مع تغيير ``@app`` إلى
``@router`` (أحداث المهامّ يكتبها المالك في outbox ويُرحّلها هذا الملفّ).

النماذج/الثوابت/المساعِدات (TaskListResponse/TaskSummary/TaskUpdateRequest/_TASK_COLS/
_TASK_STATUSES/_row_to_task/_emit_domain_event …) تبقى مُعرَّفة في ``api.main`` وتُستورَد
من هنا. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from typing import Any

import httpx
from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.api_models import TaskListResponse, TaskSummary, TaskUpdateRequest, refuse_unbound_advice
from api.command_store import CommandStore
from api.idempotency import _idem_key, _idempotent, request_digest
from api.platform_runtime import (
    _TASK_COLS,
    _TASK_STATUSES,
    _db_unavailable,
    _row_to_task,
    get_pool,
    require_permission,
    tenant_connection,
)
from api.task_irrigation_observations import list_observations
from shared.security.service_tenant_assertion import TenantAssertionError, create_tenant_assertion

router = APIRouter()

_TASK_NOT_FOUND = "المهمّة غير موجودة ضمن هذا المستأجِر"


def task_list_filters(
    field_id: str | None, task_type: str | None, status: str | None
) -> tuple[str, list[object], str, list[object]]:
    """SQL filters of the task list: ``(scope_where, scope_args, where, args)``.

    ``scope`` is field + type and feeds ``status_counts``; ``where`` adds the status filter
    and feeds the page and ``total``. Values are always bound parameters.
    """
    clauses: list[str] = []
    args: list[object] = []
    for column, value in (("field_id", field_id), ("task_type", task_type)):
        if value:
            args.append(value)
            clauses.append(f"{column} = ${len(args)}")
    scope_where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    scope_args = list(args)
    if status:
        args.append(status)
        clauses.append(f"status = ${len(args)}")
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    return scope_where, scope_args, where, args


# ─── the task of a weather operation plan (routers/weather.py) ───
def weather_task_key(req, idem: str | None, day: str) -> str:
    """One owner key per request, the same for each of its retries.

    The client's ``Idempotency-Key`` tells its requests apart; without one, the recommended day
    does (the same request for another day is another task). The request's own fields are part of
    the key either way; nothing taken from the forecast is, except that day.
    """
    body = req.model_dump(mode="json", exclude={"dry_run"})
    return "weather-plan:" + request_digest({"request": (idem or "").strip() or day, **body})


async def create_weather_task(conn, user, req, draft, idem, decision_id: str | None = None):
    """``(task row, replayed, the decision it was created from)``, created by the owner.

    field-management-service writes the task and its TASK_CREATED event (relayed into events) and
    checks the point again. It commits on its own, so the caller does this last in its transaction:
    a failure before it leaves no task, and one here takes the platform's decision record back.
    The caller relays the owner's event once its transaction, and the lock in it, has ended.
    """
    tenant = str(user.tenant_id)
    key = weather_task_key(req, idem, draft["recommended_date"])
    stored = None
    try:
        created = await owner_create_task(
            tenant,
            {
                "field_id": draft["field_id"],
                "task_type": draft["task_type"],
                "priority": draft["priority"],
                "recommended_date": draft["recommended_date"],
                "estimated_duration_min": draft["estimated_duration_min"],
                "estimated_cost_usd": draft["estimated_cost_usd"],
                "assigned_to": draft["assigned_to"],
                "notes": draft["notes"],
                "source_event_type": draft["source_event_type"],
                "source_agent": draft["source_agent"],
                "lat": req.lat,
                "lon": req.lon,
                "event_payload": {
                    "source": "weather_operation_plan",
                    "operation": req.operation,
                    "decision_id": decision_id,
                },
            },
            idempotency_key=key,
        )
        replayed, made_from = created["replayed"], created["task"].get("decision_id")
    except TaskOwnerRefused as refused:
        # The key covers the whole request, so a different body under it is the same request with
        # a newer forecast (notes, priority): the stored task answers it.
        detail = refused.detail if isinstance(refused.detail, dict) else {}
        if detail.get("code") == "idempotency_key_reused_with_different_request":
            stored = await stored_owner_task(conn, user.tenant_id, key)
        if stored is None:
            raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        replayed, made_from = True, detail.get("decision_id")
    except TaskOwnerUnavailable as unavailable:
        raise HTTPException(status_code=503, detail=str(unavailable)) from None
    return stored or owner_task_row(created["task"]), replayed, made_from


@router.get("/api/v1/tasks", response_model=TaskListResponse)
async def list_tasks(
    field_id: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    irrigation_task_id: str | None = None,
    status: str | None = None,
    task_type: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """مهامّ المستأجِر (مُرشَّحة بـRLS، واختياريّاً بحقل). الأعلى أولويّةً ثمّ الأقرب موعداً.

    ترقيم اختياريّ متوافق للخلف (F5-06): بلا ``limit`` يُرجِع كلّ الصفوف كما كان
    (total/next_cursor = None). بتمرير ``limit`` (يُقصَر إلى 1..500) يُرجِع صفحةً مع
    ``total`` و``next_cursor`` (الإزاحة التالية) فتُميّز الواجهة «كلّ السجلّات» عن «أوّل
    صفحة». irrigation_task_id يعيد آخر 200 إفادة في irrigation_observations وtasks فارغة.
    """
    if irrigation_task_id is not None:
        try:
            async with tenant_connection(user) as conn:
                result = await list_observations(conn, user, irrigation_task_id)
                return TaskListResponse(tasks=[], irrigation_observations=result["observations"])
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _db_unavailable("قراءة ملاحظات الري", exc) from exc
    order = "ORDER BY priority ASC, recommended_date ASC NULLS LAST, created_at DESC, task_id ASC"
    # PERF-04: status/type filters run in SQL so a page is a page of the filtered list, and
    # ``status_counts`` covers the whole list so a client never counts one page as the total.
    if status is not None and status not in _TASK_STATUSES:
        raise HTTPException(status_code=422, detail="حالة مهمّة غير معروفة")
    scope_where, scope_args, where, base_args = task_list_filters(field_id, task_type, status)
    paginate = limit is not None
    eff_limit = max(1, min(int(limit), 500)) if paginate else None
    eff_offset = max(0, int(offset))
    try:
        async with tenant_connection(user) as conn:
            total: int | None = None
            status_counts: dict[str, int] | None = None
            if paginate:
                total = await conn.fetchval(
                    f"SELECT COUNT(*) FROM field_tasks {where}".strip(), *base_args
                )
                status_counts = {
                    r["status"]: int(r["n"])
                    for r in await conn.fetch(
                        f"SELECT status, COUNT(*) AS n FROM field_tasks {scope_where}"
                        "GROUP BY status",
                        *scope_args,
                    )
                }
                page_args = [*base_args, eff_limit, eff_offset]
                rows = await conn.fetch(
                    f"SELECT {_TASK_COLS} FROM field_tasks {where}{order} "
                    f"LIMIT ${len(base_args) + 1} OFFSET ${len(base_args) + 2}",
                    *page_args,
                )
            else:
                rows = await conn.fetch(
                    f"SELECT {_TASK_COLS} FROM field_tasks {where}{order}", *base_args
                )
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة المهامّ", e) from e
    next_cursor: str | None = None
    if paginate and total is not None and eff_offset + len(rows) < total:
        next_cursor = str(eff_offset + (eff_limit or 0))
    return TaskListResponse(
        tasks=[_row_to_task(r, user) for r in rows],
        total=total,
        limit=eff_limit,
        next_cursor=next_cursor,
        status_counts=status_counts,
    )


@router.patch("/api/v1/tasks/{task_id}", response_model=TaskSummary)
async def update_task(
    task_id: str,
    req: TaskUpdateRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.ACTIVITY_EXECUTE)),
):
    """تحديث مهمّة (الحالة/صورة/ملاحظة) — مُرشَّح بالمستأجِر (RLS). 404 لو ليست
    للمستأجِر؛ 422 على حالة غير معروفة أو لا حقول للتحديث.

    idempotent عند وجود Idempotency-Key (UUID): إعادة صندوق الإرسال دون اتّصال تُعيد
    النتيجة الأولى بلا تحديثٍ ثانٍ ولا حدثِ تحديثٍ مكرَّر؛ والمفتاح نفسه بحمولة
    مختلفة ⇒ 409.

    انتقالُ الحالة مشروطٌ ذرّيّاً بجدول ``TASK_TRANSITIONS`` (شرط ``WHERE`` على الحالة
    الحاليّة)؛ الانتقالُ غيرُ المسموح ⇒ 409. ``completed_at`` من الجهاز (مزامنةٌ دون اتّصال)
    يُحفَظ كما هو، وبغيابه يُختَم بوقت الخادم مرّةً واحدة (إعادةُ الإنجاز لا تُزيحه)؛ وإعادةُ
    فتح مهمّةٍ منجَزة تمسحه."""
    await refuse_unbound_advice(req, unless=req.status == "cancelled")
    if req.status is not None and req.status not in _TASK_STATUSES:
        raise HTTPException(status_code=422, detail="حالة مهمّة غير معروفة")
    if (
        req.status is None
        and req.photo_url is None
        and req.notes is None
        and req.actual_cost_usd is None
    ):
        raise HTTPException(status_code=422, detail="لا حقول للتحديث")
    try:
        async with tenant_connection(user) as conn:

            async def _work():
                await _refuse_invisible_task()
                # G3 (F-D09): the close says whether an outcome was recorded. The owner commits its
                # write in its own transaction, which a refusal here cannot roll back, so
                # everything the platform can refuse comes first: a conflicting outcome is a 409
                # with nothing changed and nothing published. The outcome itself is in this
                # transaction, so an owner refusal takes it back too.
                outcome = {}
                if req.status == "completed":
                    outcome = await _record_task_outcome(conn, user, task_id, req)
                return {**await _apply(), **outcome}

            async def _refuse_invisible_task():
                # As the caller: visible and, under a farm scope, writable. The owner writes as a
                # service and does not know the user's scope.
                visible = "SELECT 1 FROM field_tasks WHERE task_id::TEXT = $1"
                if user.farm_scope_loaded:
                    visible += " AND public.sc_field_writable(field_id::text)"
                if not await conn.fetchval(visible, task_id):
                    raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

            async def _apply():
                # DATA-01 PR-2: the owner (field-management-service) writes the change under the
                # shared transition rule and records TASK_UPDATED in its outbox.
                body = {
                    key: value
                    for key, value in req.model_dump(
                        mode="json",
                        include={"status", "completed_at", "actual_cost_usd", "photo_url", "notes"},
                    ).items()
                    if value is not None
                }
                try:
                    out = await owner_update_task(
                        str(user.tenant_id), task_id, {**body, "acting_user_id": str(user.user_id)}
                    )
                except TaskOwnerRefused as refused:
                    detail = refused.detail if isinstance(refused.detail, dict) else {}
                    if refused.status == 404:
                        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND) from None
                    if detail.get("code") == "trigger_refused":
                        refusal = _INSPECTION_CLOSE_REFUSALS.get(detail.get("sqlstate"))
                        if refusal is not None:
                            raise HTTPException(status_code=409, detail=refusal) from None
                    if detail.get("code") == "illegal_task_transition":
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "error": "illegal_task_transition",
                                "from": detail.get("from"),
                                "to": req.status,
                            },
                        ) from None
                    raise HTTPException(status_code=refused.status, detail=detail) from None
                except TaskOwnerUnavailable as unavailable:
                    raise HTTPException(status_code=503, detail=str(unavailable)) from None
                await relay_after_owner_write(str(user.tenant_id))
                return _row_to_task(owner_task_row(out["task"]), user).model_dump(mode="json")

            if idem:

                async def _present_replay(receipt: dict) -> dict:
                    # Authorize against the current task and the same scope as an update.
                    visible = "SELECT 1 FROM field_tasks WHERE task_id = $1::uuid"
                    if user.farm_scope_loaded:
                        visible += " AND public.sc_field_writable(field_id::text)"
                    if not await conn.fetchval(visible, task_id):
                        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)
                    if has_permission(user, Permission.ANALYTICS_VIEW):
                        return receipt
                    return {**receipt, "actual_cost_usd": None}

                new_absent = {
                    k
                    for k in (
                        "completed_at",
                        "actual_cost_usd",
                        "outcome_result",
                        "outcome_evidence_ref",
                    )
                    if getattr(req, k) is None
                }
                digest = hashlib.sha256(
                    json.dumps(
                        # الحقلان الجديدان يُستبعَدان غائبَين فتبقى بصمةُ الطلبات القديمة كما هي.
                        {"task_id": task_id, **req.model_dump(mode="json", exclude=new_absent)},
                        sort_keys=True,
                        ensure_ascii=False,
                    ).encode("utf-8")
                ).hexdigest()
                return await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="task.update",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"task_id": task_id},
                    request_digest=digest,
                    present_replay=_present_replay,
                )
            return await _work()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        refused = _INSPECTION_CLOSE_REFUSALS.get(getattr(e, "sqlstate", None))
        if refused is not None:
            raise HTTPException(status_code=409, detail=refused) from e
        raise _db_unavailable("تحديث المهمّة", e) from e


# v277 (field-management-service's trigger on field_tasks): a pin inspection task closes only on an
# approved review of the pin's current photo evidence. The trigger refuses the UPDATE; the platform
# reads none of the inspection tables and only names the refusal (409, not a 503). The other
# v275-v277 refusals and 23505 (two writers taking the same hand-off revision, e.g. a reopen racing
# a hand-off) are conflicts with the stored state too, never an unavailable database.
_INSPECTION_CLOSE_REFUSALS = {
    "SH001": {
        "error": "inspection_review_required",
        "message": "تتطلب زيارة التفتيش اعتماد نتيجتها قبل الإغلاق",
    },
    "SH002": {
        "error": "inspection_evidence_changed",
        "message": "تغيرت صورة الزيارة بعد الاعتماد. يلزم اعتماد النسخة الجديدة",
    },
    "SH003": {
        "error": "inspection_pin_immutable",
        "message": "لا يمكن تغيير دبوس الرصد المرتبط بمهمة التفتيش",
    },
    "SH004": {
        "error": "inspection_revision_gap",
        "message": "تغيّر سجل التكليف. حدّث البيانات",
    },
    "SH005": {
        "error": "task_cost_history_trigger_only",
        "message": "سجل تكلفة المهمة يُكتب تلقائياً فقط",
    },
    "SH006": {
        "error": "inspection_handoff_chain_broken",
        "message": "لا يطابق سجل التكليف المستلم الحالي. حدّث البيانات",
    },
    "SH007": {
        "error": "inspection_self_review",
        "message": "لا يعتمد مقدّم النتيجة نتيجته",
    },
    "SH008": {
        "error": "inspection_task_closed",
        "message": "المهمة مغلقة. أعد فتحها قبل أي تكليف أو مراجعة",
    },
    "23505": {
        "error": "inspection_handoff_conflict",
        "message": "تغيّر سجل التكليف بالتزامن. حدّث البيانات",
    },
}


# ── G3: أمر العمل ⇐ مهمّة الحقل ⇐ نتيجة منسوبة ──────────────────────────────────────
# راية واحدة مُطفأة افتراضاً تحكم الكتابتين الجديدتين: إنشاء المهمّة من أمر العمل (F-D06)
# وتسجيل النتيجة عند الإغلاق (F-D09). الرابط يُحفَظ في work_orders (جدول المنصّة):
# payload.field_task_id ثمّ payload.outcome — بجوار recommendation_id وpayload.decision_id.
# الاستيرادات كسولة داخل الدوالّ كي لا تنزاح مراسي أسطر النقاط أعلاه.
WORK_ORDER_FIELD_TASK_LINK_FLAG = "WORK_ORDER_FIELD_TASK_LINK_ENABLED"
_WORK_ORDER_COLS = (
    "work_order_id::text AS work_order_id, field_id, wo_type, status, recommendation_id, "
    "payload::text AS payload"
)


def work_order_field_task_link_enabled() -> bool:
    import os

    value = os.getenv(WORK_ORDER_FIELD_TASK_LINK_FLAG, "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _work_order_dict(row) -> dict:
    return {**dict(row), "payload": json.loads(row["payload"] or "{}")}


async def create_field_task_from_work_order(user: UserSchema, work_order_id: str) -> dict:
    """F-D06: مهمّة حقل واحدة لكلّ أمر عمل — صريحة، معزولة بالمستأجِر، لا تتكرّر.

    الراية مُطفأة ⇒ لا كتابة (``reason="disabled"``). أمر عمل لمستأجِر آخر أو غير موجود ⇒
    404 (RLS). حقل لا يكتب عليه المستخدم تحت نطاق المزرعة ⇒ 403. أمر عمل مغلق
    (done/verified/cancelled) ⇒ 409. أمر عمل مربوط بمهمّة ⇒ تُعاد المهمّة نفسها (``replayed``). قفل الصفّ (FOR UPDATE) يُسلسِل الطلبين المتزامنين فلا
    تُنشأ مهمّتان. لا يُغيّر حالة أمر العمل ولا يُنفّذ شيئاً.
    """
    from core.work_order_from_recommendation import work_order_to_field_task

    from api.farm_scope import refuse_unwritable_field
    from api.platform_runtime import _assert_field_in_tenant

    answer = {"requested": True, "created": False, "replayed": False, "task_id": None}
    if not work_order_field_task_link_enabled():
        return {**answer, "reason": "disabled"}
    async with tenant_connection(user) as conn:
        row = await conn.fetchrow(
            f"SELECT {_WORK_ORDER_COLS} FROM work_orders WHERE work_order_id::text = $1 FOR UPDATE",
            str(work_order_id),
        )
        if row is None:
            raise HTTPException(status_code=404, detail="أمر العمل غير موجود ضمن هذا المستأجِر")
        wo = _work_order_dict(row)
        linked = wo["payload"].get("field_task_id")
        if linked:
            return {**answer, "replayed": True, "task_id": str(linked), "reason": "already_linked"}
        draft = work_order_to_field_task(wo)
        if draft is None:
            raise HTTPException(
                status_code=409, detail={"error": "work_order_closed", "status": wo["status"]}
            )
        await _assert_field_in_tenant(conn, draft["field_id"])
        await refuse_unwritable_field(conn, user, draft["field_id"])  # the owner checks no farm
        # DATA-01 PR-2: the owner (field-management-service) writes the task and its
        # TASK_CREATED event. One key per work order, so a retry or a concurrent request gets
        # the same task back; the work order's row lock (above) still serializes the link.
        try:
            created = await owner_create_task(
                str(user.tenant_id),
                {
                    "field_id": draft["field_id"],
                    "task_type": draft["task_type"],
                    "status": draft["status"],
                    "source_event_type": draft["source_event_type"],
                    "source_agent": draft["source_agent"],
                    "event_payload": {
                        "source": "work_order",
                        "work_order_id": wo["work_order_id"],
                        "recommendation_id": wo["recommendation_id"],
                        "decision_id": wo["payload"].get("decision_id"),
                    },
                },
                idempotency_key=f"work-order:{wo['work_order_id']}",
            )
        except TaskOwnerRefused as refused:
            raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        except TaskOwnerUnavailable as unavailable:
            raise HTTPException(status_code=503, detail=str(unavailable)) from None
        await relay_after_owner_write(str(user.tenant_id))
        task_id = created["task"]["task_id"]
        await conn.execute(
            "UPDATE work_orders SET payload = COALESCE(payload, '{}'::jsonb) "
            "|| jsonb_build_object('field_task_id', $2::text), updated_at = NOW() "
            "WHERE work_order_id::text = $1",
            wo["work_order_id"],
            task_id,
        )
    return {**answer, "created": True, "task_id": task_id, "reason": "created"}


async def _record_task_outcome(conn, user: UserSchema, task_id: str, req) -> dict:
    """F-D09: نتيجة منسوبة عند الإغلاق — فقط من نتيجة صريحة ومرجع دليلها.

    الإغلاق الإداريّ (بلا نتيجة) لا يُسجّل شيئاً ولا يُقرأ تحقّقاً زراعيّاً. تُكتب النتيجة
    على أمر العمل الذي أنتج المهمّة (``payload.outcome``) حاملةً recommendation_id
    وdecision_id، و``verified=false``؛ حالة أمر العمل لا تُمسّ. الإعادة بالنتيجة نفسها ⇒
    ``already_recorded``؛ نتيجة مختلفة لنتيجة قائمة ⇒ 409 (لا كتابة فوقها).
    """
    from datetime import UTC, datetime

    from core.work_order_from_recommendation import build_work_order_outcome

    def answer(recorded: bool, reason: str) -> dict:
        return {"outcome_recorded": recorded, "outcome_reason": reason}

    if req.outcome_result is None:
        return answer(False, "no_result_supplied")
    if not work_order_field_task_link_enabled():
        return answer(False, "disabled")
    row = await conn.fetchrow(
        f"SELECT {_WORK_ORDER_COLS} FROM work_orders WHERE payload->>'field_task_id' = $1 "
        "ORDER BY created_at ASC LIMIT 1 FOR UPDATE",
        str(task_id),
    )
    if row is None:
        return answer(False, "no_linked_work_order")
    wo = _work_order_dict(row)
    outcome = build_work_order_outcome(
        wo,
        task_id=task_id,
        result=req.outcome_result,
        evidence_ref=req.outcome_evidence_ref,
        recorded_by=str(user.user_id),
    )
    if outcome is None:
        return answer(False, "no_result_supplied")
    existing = wo["payload"].get("outcome")
    if existing:
        same = all(existing.get(k) == outcome[k] for k in ("result", "evidence_ref", "task_id"))
        if same:
            return answer(True, "already_recorded")
        raise HTTPException(
            status_code=409,
            detail={"error": "outcome_already_recorded", "work_order_id": wo["work_order_id"]},
        )
    outcome["recorded_at"] = datetime.now(UTC).isoformat()
    await conn.execute(
        "UPDATE work_orders SET payload = COALESCE(payload, '{}'::jsonb) "
        "|| jsonb_build_object('outcome', $2::jsonb), updated_at = NOW() "
        "WHERE work_order_id::text = $1",
        wo["work_order_id"],
        json.dumps(outcome, ensure_ascii=False),
    )
    return answer(True, "recorded")


# ── The owner of field_tasks (DATA-01 PR-2, ADR-0044) ────────────────────────────────────────
# field-management-service owns ``field_tasks`` and keeps each task change's domain event in its
# outbox (v315). The platform no longer writes the table: it creates and updates tasks through the
# owner's routes, and :func:`relay_task_events` moves the owner's outbox rows into the platform's
# ``events`` table, once per outbox row (``payload.owner_event_id``), then acks them after its commit.
#
# Every call carries the shared service token and a tenant assertion signed as ``sahool-platform``
# (``FIELD_SERVICE_TENANT_ASSERTION_KEY``), like the other callers of that service. Any failure is
# a :class:`TaskOwnerUnavailable` (503 at the route), never a silent local write.

OWNER_CALLER = "sahool-platform"
OWNER_TASKS_PATH = "/internal/field-tasks/tasks"
OWNER_EVENTS_PATH = "/internal/field-tasks/events"
OWNER_ACK_PATH = "/internal/field-tasks/events/ack"


class TaskOwnerUnavailable(RuntimeError):
    """The owner could not be reached or refused for a reason other than the request itself."""


class TaskOwnerRefused(Exception):
    """The owner answered 4xx: ``status`` and ``detail`` pass through to the caller's route."""

    def __init__(self, status: int, detail: Any):
        super().__init__(status)
        self.status, self.detail = status, detail


def _owner_base_url() -> str:
    url = os.getenv("FIELD_SERVICE_URL", "").rstrip("/")
    if not url:
        raise TaskOwnerUnavailable("field_task_owner_not_configured")
    return url


def _owner_headers(tenant_id: str, method: str, path: str, idempotency_key: str | None = None):
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    key = os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "")
    if not token or not key:
        raise TaskOwnerUnavailable("field_task_owner_credentials_missing")
    request_id = str(uuid.uuid4())
    try:
        assertion = create_tenant_assertion(
            key,
            OWNER_CALLER,
            str(tenant_id),
            key_id=os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current"),
            method=method,
            path=path,
            request_id=request_id,
        )
    except TenantAssertionError as exc:
        raise TaskOwnerUnavailable("field_task_owner_assertion_failed") from exc
    headers = {
        "X-Agent-Token": token,
        "X-Service-Name": OWNER_CALLER,
        "X-Tenant-Id": str(tenant_id),
        "X-Request-Id": request_id,
        "X-Tenant-Assertion": assertion,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


async def _owner_call(method: str, path: str, tenant_id: str, *, body=None, params=None, key=None):
    url = _owner_base_url() + path
    headers = _owner_headers(tenant_id, method, path, key)
    try:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.request(method, url, json=body, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise TaskOwnerUnavailable("field_task_owner_unreachable") from exc
    if resp.status_code in (200, 201):
        return resp.json()
    if 400 <= resp.status_code < 500 and resp.status_code not in (401, 403):
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = None
        raise TaskOwnerRefused(resp.status_code, detail)
    raise TaskOwnerUnavailable(f"field_task_owner_http_{resp.status_code}")


def owner_task_row(task: dict) -> dict:
    """The owner's JSON task as the row shape ``platform_runtime._row_to_task`` reads."""
    from datetime import date, datetime
    from decimal import Decimal

    row = dict(task)
    for key in ("completed_at", "created_at", "updated_at"):
        if isinstance(row.get(key), str):
            row[key] = datetime.fromisoformat(row[key])
    if isinstance(row.get("recommended_date"), str):
        row["recommended_date"] = date.fromisoformat(row["recommended_date"])
    for key in ("estimated_cost_usd", "actual_cost_usd"):
        if isinstance(row.get(key), str):
            row[key] = Decimal(row[key])
    return row


async def owner_create_task(tenant_id: str, body: dict, idempotency_key: str) -> dict:
    """Create through the owner; the same key and body replay the stored task."""
    return await _owner_call("POST", OWNER_TASKS_PATH, tenant_id, body=body, key=idempotency_key)


async def stored_owner_task(conn, tenant_id: str, idempotency_key: str):
    """The task the owner stored under ``idempotency_key`` (a row of ``_TASK_COLS``), or None."""
    return await conn.fetchrow(
        f"SELECT {_TASK_COLS} FROM field_tasks"
        " WHERE tenant_id = $1::uuid AND scouting_idempotency_key = $2",
        str(tenant_id),
        idempotency_key,
    )


async def owner_update_task(tenant_id: str, task_id: str, body: dict) -> dict:
    path = f"{OWNER_TASKS_PATH}/{task_id}"
    return await _owner_call("PATCH", path, tenant_id, body=body)


#: How long a relay waits for a pool connection; the request that triggers it holds one already.
RELAY_ACQUIRE_TIMEOUT_S = 2.0
#: How long a relay waits for another relay of the same tenant (or any other lock) before it gives
#: up; its events stay pending at the owner.
RELAY_LOCK_TIMEOUT_MS = 2000


async def relay_after_owner_write(tenant_id: str) -> dict | None:
    """Relay the tenant's owner events right after the platform's own write, best-effort.

    The owner has committed the task and its outbox row before it answered, so the relay does not
    depend on the request's transaction: it uses its own connection, and a rollback of the request
    cannot drop an event. A failure is logged and never fails the request; the outbox stays the
    source, and the tenant's next write relays the oldest pending events again.
    """
    import logging

    tenant = str(tenant_id)
    try:
        return await relay_task_events(tenant)
    except Exception as exc:  # noqa: BLE001 - best-effort by design, the outbox keeps the event
        logging.getLogger(__name__).warning(
            "field task event relay deferred for tenant %s: %s", tenant, type(exc).__name__
        )
        return None


async def relay_task_events(tenant_id: str, *, limit: int = 100) -> dict:
    """Copy up to ``limit`` of the tenant's pending owner events into ``events``, commit, then ack.

    The order is the contract: the owner is told "delivered" only after the platform's commit, so
    a failed commit leaves the event pending. The relay therefore owns its transaction and takes
    no connection from its caller, whose open transaction would make the commit a savepoint; and
    no pool connection is held during the two calls to the owner.

    A crash or an ack that fails after the commit makes the same event come back; it is found by
    its owner event id (:func:`_write_owner_events`), not written again, and acked. An event that
    cannot be written is ``failed``: logged, not acked, and the others go through without it.
    """
    tenant = str(tenant_id)
    pool = get_pool()
    pending = (await _owner_call("GET", OWNER_EVENTS_PATH, tenant, params={"limit": limit}))[
        "events"
    ]
    if not pending:
        return {"relayed": 0, "duplicates": 0, "failed": 0, "acknowledged": 0}
    async with pool.acquire(timeout=RELAY_ACQUIRE_TIMEOUT_S) as conn, conn.transaction():
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true), set_config('lock_timeout', $2, true)",
            tenant,
            f"{RELAY_LOCK_TIMEOUT_MS}ms",
        )
        written, failed = await _write_owner_events(conn, tenant, pending)
    # Committed. Only now may the owner drop these events from its pending list.
    stored = [e["event_id"] for e in pending if e["event_id"] not in failed]
    acknowledged = 0
    if stored:
        answer = await _owner_call("POST", OWNER_ACK_PATH, tenant, body={"event_ids": stored})
        acknowledged = answer["acknowledged"]
    return {
        "relayed": written,
        "duplicates": len(stored) - written,
        "failed": len(failed),
        "acknowledged": acknowledged,
    }


async def _write_owner_events(conn, tenant: str, pending: list[dict]) -> tuple[int, set[str]]:
    """Write each owner event that ``events`` does not hold yet: (how many, ids that failed).

    An owner event's identity is its outbox row id, kept in ``payload.owner_event_id``. It is
    checked here, not left to ``emit_event``: v18 deduplicates on the payload and the calendar day,
    v318 only on a command id, and the owner's id is not a command. The tenant's advisory lock is
    held until the commit, so a concurrent relay reads ``events`` after this one's rows are there.
    The read goes through the ``(entity_type, entity_id, ...)`` index. Each event has its own
    savepoint, so one that is refused takes back only itself.
    """
    import logging
    from datetime import datetime

    from api.event_bus import EventBus, EventSource, EventType

    # A statement of its own: under READ COMMITTED the check below then sees every relay that
    # held the lock before.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"field-task-relay:{tenant}"
    )
    present = {
        row["owner_event_id"]
        for row in await conn.fetch(
            "SELECT payload->>'owner_event_id' AS owner_event_id FROM events"
            " WHERE entity_type = 'task' AND entity_id = ANY($1::text[]) AND tenant_id = $2::uuid"
            " AND payload->>'owner_event_id' = ANY($3::text[])",
            list({e["task_id"] for e in pending}),
            tenant,
            [e["event_id"] for e in pending],
        )
    }
    bus = EventBus(get_pool(), conn=conn)
    written, failed = 0, set()
    for event in pending:
        if event["event_id"] in present:
            continue
        try:
            async with conn.transaction():
                emitted = await bus.emit(
                    event_type=EventType[event["event_type"]],
                    entity_type="task",
                    entity_id=event["task_id"],
                    tenant_id=tenant,
                    payload={
                        **event["payload"],
                        "owner_event_id": event["event_id"],
                        "task_updated_at": event["task_updated_at"],
                    },
                    source=EventSource.SYSTEM,
                    actor_id=event.get("actor_ref") or OWNER_CALLER,
                    occurred_at=datetime.fromisoformat(event["created_at"]),
                )
        except Exception as exc:  # noqa: BLE001 - this event stays pending; the rest go on
            failed.add(event["event_id"])
            logging.getLogger(__name__).error(
                "field task event %s of tenant %s not relayed, left pending: %s",
                event["event_id"],
                tenant,
                type(exc).__name__,
            )
            continue
        written += not emitted.was_duplicate
    return written, failed
