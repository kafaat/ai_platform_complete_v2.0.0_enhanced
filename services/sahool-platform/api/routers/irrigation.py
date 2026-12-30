"""api/routers/irrigation.py — الريّ (Valves / Schedules / Soil / Water Analysis)
==================================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ التسع حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
دوالّ ``api.soil_moisture_advisor`` تُستورَد مباشرةً من وحدتها (نُقل استيرادها هنا
لإزالة F401 من main بعد نقل دالّتيها). أحداث الصمّامات (_emit_domain_event) تُنقَل
حرفيّاً بأسماء EventType نفسها (لا تغيير). لتفادي الاستيراد الدائريّ: ``api.main``
يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

import logging

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.api_models import WaterAnalysisRequest, refuse_unbound_advice
from api.canonical_well_capability import (
    WQ_DECISION_GRADE_QUALITIES,
    WaterQualityRefused,
    WaterQualitySampleRequest,
    record_water_quality,
    water_quality_sample_problem,
)
from api.command_store import CommandStore
from api.farm_scope import (
    on_visible_field,
    refuse_ungranted_field,
    refuse_ungranted_row,
    require_water_source_access,
)
from api.idempotency import _idem_key, _idempotent, model_digest, request_digest
from api.irrigation_commissioning_runtime import newest_commissioning_records
from api.irrigation_models import (
    ScheduleRequest,
    ValveRequest,
    ValveStateRequest,
    _parse_time,
    plan_run_ledger_action,
    schedules_overlap,
    valve_close_volume_conflict,
)
from api.platform_runtime import (
    _assert_field_in_tenant,
    _db_unavailable,
    _emit_domain_event,
    get_current_user,
    get_pool,
    require_permission,
    tenant_connection,
)
from api.routers.rbac import require_current_specialty
from api.soil_moisture_advisor import (
    irrigation_guidance,
    list_soil_types,
)
from api.water_ledger_auto import run_closed_sql
from api.water_quality_review import ReviewedWaterMeasurement, require_reviewed_source

router = APIRouter()

_log = logging.getLogger("sahool.irrigation")

# Farm scope (ADR-0053): a valve or a schedule is on its field's farm. One that names no field is
# the owner's; a schedule without its own field is on its valve's.
_VALVE_FIELD = "SELECT field_id FROM irrigation_valves WHERE valve_id = $1"
_SCHEDULE_FIELD = (
    "COALESCE(irrigation_schedules.field_id, (SELECT v.field_id FROM irrigation_valves v "
    "WHERE v.valve_id = irrigation_schedules.valve_id))"
)
ON_VISIBLE_VALVE = on_visible_field("irrigation_valves.field_id")
ON_VISIBLE_SCHEDULE = on_visible_field(_SCHEDULE_FIELD)
# The valve of a schedule may be on another field than the schedule: then its id is not told.
_VALVE_SEEN = on_visible_field(
    "(SELECT v.field_id FROM irrigation_valves v WHERE v.valve_id = irrigation_schedules.valve_id)"
)
_SCHEDULE_COLUMNS = (
    f"schedule_id, field_id, CASE WHEN {_VALVE_SEEN} THEN valve_id END AS valve_id, name, "
    "start_time, duration_min, days_of_week, water_target_mm, enabled, last_run_at"
)
_NO_VALVE = "الصمّام غير موجود"
_NO_SCHEDULE = "جدول الريّ غير موجود"
_NO_FIELD = "الحقل غير موجود ضمن هذا المستأجِر"


async def _refuse_ungranted_target(conn, user, field_id: str | None) -> None:
    """The same for the field a new row names; one that names none is the owner's to add (403)."""
    await refuse_ungranted_field(conn, user, field_id, None if field_id is None else _NO_FIELD)


async def _require_tenant_field(conn, field_id: str | None, tenant_id) -> None:
    """A field that is named is this tenant's, whatever the farm switch says.

    كـ_assert_field_in_tenant مع شرط المستأجر صراحةً (R14): حقلُ غيرك 404 كحقلٍ غائب، وقيد FK
    لا يمرّ عبر RLS فيقبله.
    """
    if field_id is not None and not await conn.fetchval(
        "SELECT 1 FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid",
        field_id,
        str(tenant_id),
    ):
        raise HTTPException(status_code=404, detail=_NO_FIELD)


async def _end_known_runs(conn, user, valve_id: str) -> None:
    """Store the end of the valve's ``running`` runs that already had one (``run_closed_sql``).

    Before the valve's own row changes: ``last_changed_at`` may be the only record of that end, and
    a later CLOSE must not move it. Best effort, as :func:`_record_run_ledger`.
    """
    ended = run_closed_sql("i")
    try:
        async with conn.transaction():
            await conn.execute(
                f"UPDATE irrigation_runs i SET stopped_at = {ended}, status = 'completed'"
                " WHERE i.tenant_id = $1::uuid AND i.valve_id = $2 AND i.status = 'running'"
                f" AND {ended} IS NOT NULL",
                str(user.tenant_id),
                valve_id,
            )
    except Exception:  # noqa: BLE001 — as below
        _log.warning("irrigation_runs known ends not stored (valve=%s)", valve_id)


async def _record_run_ledger(conn, user, valve_id: str, field_id, req: ValveStateRequest) -> None:
    """أثر جانبيّ best-effort (v29.5-op-2): يُدوّن حدث تشغيل الريّ في ``irrigation_runs``.

    فتح ⇒ صفّ تشغيل جديد ('running'). إغلاق ⇒ إغلاق كلّ تشغيلٍ جارٍ للصمّام (stopped_at
    + status='completed'): الصمّامُ شيءٌ واحد، وما بقي جارياً حجب الحقل بلا نهاية. داخل savepoint (``conn.transaction()``)
    كي لا يكسر فشل الدفتر عمليّة الصمّام نفسها (fail-safe) مع البقاء ضمن معاملة الطلب.

    The close never writes the client's ``volume_l``/``volume_mm``: this route records an
    intent, and the daily water-balance worker books every completed run's ``volume_mm`` as
    recorded applied water. A completed run without a volume is booked honestly as
    ``volume_untracked`` (irrigation happened, amount unknown). Measured water reaches the
    ledger through the as-applied verifier or a human irrigation report, not through here.
    """
    action = plan_run_ledger_action(req.status)
    if action is None:
        return
    try:
        async with conn.transaction():  # savepoint: يرتدّ وحده دون كسر عمليّة الصمّام
            if action == "open_run":
                await conn.execute(
                    """INSERT INTO irrigation_runs
                        (tenant_id, field_id, valve_id, started_at, trigger_source, status)
                       VALUES ($1::uuid, $2, $3, NOW(), 'valve_api', 'running')""",
                    str(user.tenant_id),
                    field_id,
                    valve_id,
                )
            else:  # close_run — كلّ تشغيلٍ جارٍ لهذا الصمّام وحده
                await conn.execute(
                    """UPDATE irrigation_runs
                          SET stopped_at = NOW(),
                              status     = 'completed'
                        WHERE tenant_id = $1::uuid AND valve_id = $2
                          AND status = 'running'""",
                    str(user.tenant_id),
                    valve_id,
                )
    except Exception:  # noqa: BLE001 — best-effort: فشل الدفتر لا يكسر عمليّة الصمّام
        _log.warning("irrigation_runs ledger write failed (valve=%s, action=%s)", valve_id, action)


@router.post("/api/v1/irrigation/valves", status_code=201)
async def register_valve(
    req: ValveRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
):
    """يسجّل صمّام ريّ ضمن المستأجِر (RLS). idempotent: Idempotency-Key (UUID)
    يمنع تكرار التسجيل عند إعادة الموبايل (offline)."""
    import uuid as _uuid

    await refuse_unbound_advice(req)
    valve_id = "vlv_" + _uuid.uuid4().hex[:12]
    async with tenant_connection(user) as conn:
        await _refuse_ungranted_target(conn, user, req.field_id)

        async def _work():
            await _require_tenant_field(conn, req.field_id, user.tenant_id)
            if req.device_id is not None and not await conn.fetchval(
                "SELECT 1 FROM iot_devices WHERE device_id = $1 AND tenant_id = $2::uuid",
                req.device_id,
                str(user.tenant_id),
            ):
                raise HTTPException(status_code=404, detail="device_not_found")
            await conn.execute(
                """INSERT INTO irrigation_valves
                    (valve_id, tenant_id, name, field_id, device_id, valve_type, flow_rate_lpm)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7)""",
                valve_id,
                str(user.tenant_id),
                req.name,
                req.field_id,
                req.device_id,
                req.valve_type,
                req.flow_rate_lpm,
            )
            # حدث تسجيل الصمّام ضمن نفس المعاملة (نمط outbox) — يُغلق فجوة «كتابة بلا
            # حدث» فيصبح دورة حياة الصمّام مرئيّة لتيّار الأحداث/الوكلاء. داخل _work
            # كي يُحفظ ضمن حدود idempotent ويُعاد ذرّيّاً مع الكتابة.
            await _emit_domain_event(
                conn,
                user,
                "IRRIGATION_VALVE_REGISTERED",
                "irrigation_valve",
                valve_id,
                {"field_id": req.field_id, "valve_type": req.valve_type},
            )
            # نُعيد النتيجة لتُخزَّن كنتيجة أمر idempotent وتُعاد حرفيّاً عند الإعادة
            # (مع حفظ valve_id الأصليّ).
            return {"valve_id": valve_id, "name": req.name, "message_ar": "سُجّل الصمّام"}

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="valve.register",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"valve_id": valve_id, "field_id": req.field_id},
                request_digest=model_digest(req),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/irrigation/valves")
async def list_valves(user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW))):
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            "SELECT valve_id, name, field_id, device_id, valve_type, status, flow_rate_lpm, "
            f"last_changed_at FROM irrigation_valves WHERE {ON_VISIBLE_VALVE} ORDER BY name"
        )
        # ADR-0060: what an automatic run would need of each valve, and what waits for approval.
        records = await newest_commissioning_records(conn, str(user.tenant_id))
    return [
        {
            "valve_id": r["valve_id"],
            "name": r["name"],
            "field_id": r["field_id"],
            "device_id": r["device_id"],
            "valve_type": r["valve_type"],
            "status": r["status"],
            "flow_rate_lpm": float(r["flow_rate_lpm"]) if r["flow_rate_lpm"] is not None else None,
            "last_changed_at": r["last_changed_at"].isoformat() if r["last_changed_at"] else None,
            "flow_test": records["flow"].get(r["valve_id"]),
            "flow_test_waiting": records["waiting"].get(r["valve_id"]),
            "field_soak": records["soak"].get(r["field_id"]),
        }
        for r in rows
    ]


@router.post("/api/v1/irrigation/valves/{valve_id}/state")
async def set_valve_state(
    valve_id: str,
    req: ValveStateRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
):
    """يسجّل نيّة فتح/إغلاق الصمّام + الحالة. التشغيل الفيزيائي الفعلي يمرّ عبر
    actuator-service/automation مع موافقة بشريّة (HIL) — هذه النقطة لا تُشغّل
    العتاد مباشرةً (مبدأ: لا تشغيل آليّ بلا ضابط). idempotent: Idempotency-Key
    (UUID) يمنع تكرار أمر التشغيل عند إعادة الموبايل (offline)."""
    await refuse_unbound_advice(req, unless=req.status == "closed")
    async with tenant_connection(user) as conn:
        await refuse_ungranted_row(conn, user, _VALVE_FIELD, valve_id, _NO_VALVE)

        async def _work():
            await _end_known_runs(conn, user, valve_id)
            updated = await conn.fetchrow(
                "UPDATE irrigation_valves SET status = $1, last_changed_at = NOW() "
                "WHERE valve_id = $2 RETURNING valve_id, field_id, last_changed_at",
                req.status,
                valve_id,
            )
            if not updated:
                # 404 داخل _work ⇒ يرتدّ إدراج الأمر معه (لا أمر «ناجح» يتيم على صمّام
                # غير موجود)، فإعادة لاحقة بعد إنشاء الصمّام تُنفَّذ من جديد بأمان.
                raise HTTPException(status_code=404, detail=_NO_VALVE)
            # حدث تغيّر حالة الصمّام ضمن نفس المعاملة (نمط outbox) — يجعل دورة فتح/إغلاق
            # مرئيّة لتيّار الأحداث/الوكلاء (الحالة + changed_at يميّز فتحاً ثانياً في اليوم، C-14).
            # داخل _work كي يُحفظ ضمن حدود idempotent ويُعاد ذرّيّاً مع الكتابة.
            await _emit_domain_event(
                conn,
                user,
                "IRRIGATION_VALVE_STATE_CHANGED",
                "irrigation_valve",
                valve_id,
                {"status": req.status, "changed_at": str(updated.get("last_changed_at"))},
                critical=True,  # تحوّل حالة actuator فيزيائيّ — fail-closed
            )
            # Two reported volumes that contradict the field area are refused (422, rolled
            # back with the valve update); consistent ones are still not booked as applied.
            if req.volume_l is not None and req.volume_mm is not None and updated["field_id"]:
                area = await conn.fetchval(
                    "SELECT area_ha FROM fields WHERE field_id = $1", updated["field_id"]
                )
                conflict = valve_close_volume_conflict(req.volume_l, req.volume_mm, area)
                if conflict:
                    raise HTTPException(status_code=422, detail=conflict)
            # دفتر التشغيل الفيزيائيّ (v29.5-op-2): فتح ⇒ صفّ تشغيل جديد، إغلاق ⇒ إغلاق
            # كلّ تشغيلٍ جارٍ للصمّام. best-effort داخل savepoint — لا يكسر عمليّة الصمّام.
            await _record_run_ledger(conn, user, valve_id, updated["field_id"], req)
            out = {"valve_id": valve_id, "status": req.status, "message_ar": "سُجّلت حالة الصمّام"}
            if req.volume_l is not None or req.volume_mm is not None:
                out["reported_volume_booked"] = False
                out["reported_volume_note"] = (
                    "valve state is an intent record; reported volumes are not booked as "
                    "applied water (use the as-applied verifier or an irrigation report)"
                )
            return out

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="valve.set_state",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"valve_id": valve_id, "status": req.status},
                request_digest=model_digest(req, valve_id),
            )
        else:
            result = await _work()
    return result


def _schedule_request_digest(req: ScheduleRequest) -> str:
    """بصمة الحمولة المؤثّرة (D4) — تُميِّز الإعادةَ الصادقة عن إعادة استعمال المفتاح.

    النموذج بعد التحقّق (القيم الافتراضيّة مُطبَّقة) بمفاتيح مرتّبة، ووقت البدء بصيغته
    المحلَّلة: «06:30» و«06:30:00» وترتيب مفاتيح JSON لا تصنع تعارضاً.
    """
    effective = req.model_dump(mode="json")
    effective["start_time"] = _parse_time(req.start_time).isoformat()
    return request_digest(effective)


async def _resolve_schedule_field(conn, req: ScheduleRequest, tenant_id) -> str | None:
    """يحسم حقل الجدول (UI-M1): الصمّام المرتبط بحقل يفرض حقله.

    كان req.field_id يُدرَج كما هو، فجدولٌ على صمّام الحقل A بلا field_id (نموذج الموبايل)
    يُحفظ بلا حقل ولا يظهر في ``GET ?field_id=A``. الآن: صمّام غير موجود ضمن المستأجِر ⇒
    404؛ حقلٌ مُرسَل يخالف حقل الصمّام ⇒ 422 (لا ربط متناقض)؛ وإلّا يُشتقّ من الصمّام. والحقل
    المحسوم يُتحقَّق أنّه يخصّ المستأجِر (قيد FK لا يمرّ عبر RLS). جدول بلا صمّام ولا حقل
    يبقى غير مربوط كما كان (الويب يجعل الحقل اختياريّاً).
    """
    field_id = req.field_id
    if req.valve_id is not None:
        # المستأجر صراحةً إلى جانب RLS (R14): صمّام مستأجرٍ آخر يُردّ 404 نفسه لصمّامٍ غير
        # موجود حتى تحت دورٍ يتجاوز RLS، فلا يُشتقّ منه حقل ولا يُكشف وجوده.
        valve = await conn.fetchrow(
            "SELECT valve_id, field_id FROM irrigation_valves "
            "WHERE valve_id = $1 AND tenant_id = $2::uuid",
            req.valve_id,
            str(tenant_id),
        )
        if not valve:
            raise HTTPException(status_code=404, detail=_NO_VALVE)
        valve_field = valve["field_id"]
        if valve_field is not None:
            if field_id is not None and field_id != valve_field:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"الصمّام {req.valve_id} مرتبط بالحقل {valve_field} لا بالحقل "
                        f"{field_id} — اختر صمّام هذا الحقل أو أغفِل field_id"
                    ),
                )
            field_id = valve_field
    await _require_tenant_field(conn, field_id, tenant_id)
    # لا صمّام ولا حقل ⇒ None: «جدول غير مرتبط بحقل» (OD-1) — الحقل اختياريّ ولا يُفرَض.
    return field_id


@router.post("/api/v1/irrigation/schedules", status_code=201)
async def create_schedule(
    req: ScheduleRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
):
    """ينشئ جدول ريّ. idempotent عند وجود Idempotency-Key (UUID) — UI-M2: الموبايل يُعيد
    POST نفسه بعد ضياع الردّ، وبلا استهلاك المفتاح كانت الإعادة تُنشئ جدولاً ثانياً (بلا
    صمّام) أو تصطدم بالجدول الأوّل فتردّ 409 تعارضاً كاذباً رغم نجاح الحفظ. الإعادة الصادقة
    تُعيد النتيجة الأولى؛ والمفتاح نفسه بحمولة مختلفة ⇒ 409."""
    import uuid as _uuid

    await refuse_unbound_advice(req)
    schedule_id = "sch_" + _uuid.uuid4().hex[:12]
    start = _parse_time(req.start_time)
    dows = req.days_of_week
    if dows is not None and any(d < 0 or d > 6 for d in dows):
        raise HTTPException(status_code=400, detail="days_of_week يجب أن تكون 0..6")
    async with tenant_connection(user) as conn:
        if req.valve_id is not None:
            # On a valve that names a field, another field is refused below (422).
            await refuse_ungranted_row(conn, user, _VALVE_FIELD, req.valve_id, _NO_VALVE)
        else:
            await _refuse_ungranted_target(conn, user, req.field_id)

        async def _work():
            field_id = await _resolve_schedule_field(conn, req, user.tenant_id)
            # حارس تعارُض (v29.5-op-3): جدولان فعّالان على نفس الصمّام يتداخلان زمنيّاً ⇒
            # خطر فتح مزدوج للصمّام. جداول الريّ متكرّرة (TIME + مدّة + أيّام)، فالكشف على
            # مستوى التطبيق (لا EXCLUDE مفردة). يُتخطّى إن كان الجديد مُعطّلاً أو بلا صمّام
            # (لا فتح ⇒ لا تعارُض)؛ RLS يحصر الاستعلام في المستأجِر. داخل _work كي لا تصطدم
            # الإعادةُ الصادقة بالجدول الذي أنشأه طلبها الأوّل.
            if req.valve_id is not None and req.enabled:
                existing = await conn.fetch(
                    f"""SELECT schedule_id, start_time, duration_min, days_of_week,
                              {ON_VISIBLE_SCHEDULE} AS seen
                         FROM irrigation_schedules
                        WHERE valve_id = $1 AND enabled = TRUE""",
                    req.valve_id,
                )
                for row in existing:
                    other_days = (
                        list(row["days_of_week"]) if row["days_of_week"] is not None else None
                    )
                    if schedules_overlap(
                        start,
                        req.duration_min,
                        dows,
                        row["start_time"],
                        row["duration_min"],
                        other_days,
                    ):
                        # One left on another farm by a valve that moved is refused, not named.
                        named = f"({row['schedule_id']}) " if row["seen"] else ""
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                "يتعارض جدول الريّ مع جدول قائم على نفس الصمّام "
                                f"{named}— عدّل الوقت/المدّة/الأيّام أو الصمّام"
                            ),
                        )
            await conn.execute(
                """INSERT INTO irrigation_schedules
                    (schedule_id, tenant_id, field_id, valve_id, name, start_time,
                     duration_min, days_of_week, water_target_mm, enabled)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10)""",
                schedule_id,
                str(user.tenant_id),
                field_id,
                req.valve_id,
                req.name,
                start,
                req.duration_min,
                dows,
                req.water_target_mm,
                req.enabled,
            )
            # حدث إنشاء جدول الريّ (تفاعليّ): يبثّه وكيل الإشعارات. نفس المعاملة (outbox)؛
            # _emit_domain_event آمن (يبتلع أخطاءه) فلا يكسر النقطة.
            await _emit_domain_event(
                conn,
                user,
                "IRRIGATION_SCHEDULE_CREATED",
                "irrigation_schedule",
                schedule_id,
                {"field_id": field_id, "valve_id": req.valve_id},
            )
            return {"schedule_id": schedule_id, "name": req.name, "message_ar": "أُنشئ جدول الريّ"}

        if idem:
            return await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="irrigation_schedule.create",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={},
                request_digest=_schedule_request_digest(req),
            )
        return await _work()


@router.get("/api/v1/irrigation/schedules")
async def list_schedules(
    field_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW)),
):
    """جداول ري محفوظة فقط.

    عند تمرير ``field_id`` نثبت ملكية الحقل أولاً حتى لا تكشف واجهة Field Workspace
    جدولاً لحقل خارج المستأجر حتى لو كانت RLS في وضع متراخٍ في بيئة تطوير. لا توجد
    جداول افتراضية أو خطة ري مصطنعة من الواجهة.
    """
    try:
        async with tenant_connection(user) as conn:
            if field_id:
                await _assert_field_in_tenant(conn, field_id)
                rows = await conn.fetch(
                    f"SELECT {_SCHEDULE_COLUMNS} FROM irrigation_schedules "
                    "WHERE field_id = $1 ORDER BY start_time",
                    field_id,
                )
            else:
                rows = await conn.fetch(
                    f"SELECT {_SCHEDULE_COLUMNS} FROM irrigation_schedules "
                    f"WHERE {ON_VISIBLE_SCHEDULE} ORDER BY start_time"
                )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة جداول الري", exc) from exc
    return [
        {
            "schedule_id": r["schedule_id"],
            "field_id": r["field_id"],
            "valve_id": r["valve_id"],
            "name": r["name"],
            "start_time": r["start_time"].isoformat() if r["start_time"] else None,
            "duration_min": r["duration_min"],
            "days_of_week": (list(r["days_of_week"]) if r["days_of_week"] is not None else None),
            "water_target_mm": (
                float(r["water_target_mm"]) if r["water_target_mm"] is not None else None
            ),
            "enabled": r["enabled"],
            "last_run_at": r["last_run_at"].isoformat() if r["last_run_at"] else None,
        }
        for r in rows
    ]


@router.delete("/api/v1/irrigation/schedules/{schedule_id}")
async def delete_schedule(
    schedule_id: str,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
):
    async with tenant_connection(user) as conn:
        field_sql = f"SELECT {_SCHEDULE_FIELD} FROM irrigation_schedules WHERE schedule_id = $1"
        await refuse_ungranted_row(conn, user, field_sql, schedule_id, _NO_SCHEDULE)
        deleted = await conn.fetchval(
            "DELETE FROM irrigation_schedules WHERE schedule_id = $1 RETURNING schedule_id",
            schedule_id,
        )
        if not deleted:
            raise HTTPException(status_code=404, detail=_NO_SCHEDULE)
    return {"schedule_id": schedule_id, "message_ar": "حُذف جدول الريّ"}


@router.get("/api/v1/irrigation/soil-types")
def irrigation_soil_types_endpoint():
    """أنواع التربة وقيمها المرجعيّة (سعة حقليّة/نقطة ذبول)."""
    return list_soil_types()


@router.get("/api/v1/irrigation/moisture-decision")
def irrigation_moisture_decision_endpoint(
    vwc: float,
    soil_type: str | None = None,
    crop: str | None = None,
    growth_stage: str | None = None,
    theta_fc: float | None = None,
    theta_wp: float | None = None,
    root_depth_m: float | None = None,
):
    """قرار ريّ ذكي من قراءة مستشعر الرطوبة (VWC → RWC → قرار + كمّيّة).

    vwc: الرطوبة الحجميّة من المستشعر (0-1). soil_type: قوام من soil-types.
    theta_fc/theta_wp: قيم مُعايَرة ميدانيّاً (اختياري، الأدقّ).
    root_depth_m: عمق منطقة الجذور لحساب كمّيّة الريّ (اختياري).
    """
    return irrigation_guidance(vwc, soil_type, crop, growth_stage, theta_fc, theta_wp, root_depth_m)


@router.post("/api/v1/irrigation/water-analysis")
def irrigation_water_analysis(
    req: WaterAnalysisRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يحلّل عيّنة ماء ريّ: SAR/RSC + تصنيف الملوحة/الصوديوم/القلويّة.

    صدق: يُعلِن المؤشّر غير المحسوب (نقص أيونات) صراحةً — لا تقدير مفبرَك.
    حسابيّ بحت (لا قاعدة)؛ التفويض مطلوب (سيادة الوصول). لا يُخزَّن ولا يُربط بحقل:
    ``persisted: false`` صريح، و``field_id`` يُرفض في النموذج (422)."""
    from core.irrigation_water_analysis import WaterSample, analyze_water_sample

    try:
        sample = WaterSample(**req.model_dump(exclude={"field_id"}))
        # The category is caller-supplied; neither a well identity nor ownership is verified.
        provenance = (
            "caller_declared_unverified"
            if "source" in req.model_fields_set
            else "implicit_default_unverified"
        )
        return {
            **analyze_water_sample(sample),
            "persisted": False,
            "source_evidence": provenance,
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# WAT-11: record an observed water quality sample (rules in api.canonical_well_capability).
@router.post("/api/v1/irrigation/water-sources/{source_id}/quality-samples", status_code=201)
async def record_water_quality_sample(
    source_id: str,
    req: WaterQualitySampleRequest | ReviewedWaterMeasurement,
    field_id: str | None = None,
    assignment_revision: str | None = None,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
):
    """Append one observed sample to a water source of the caller's tenant. A decision-grade
    sample also needs DECISION_APPROVE, a laboratory and a report reference. DECISION-02: a
    high-risk one waits for a second specialist, who approves it here with
    ``approves_sample_id`` (rules in api.canonical_well_capability)."""
    import uuid
    from datetime import UTC, datetime

    import asyncpg
    from core.authorization import has_permission

    try:
        # One spelling per source: the lock key, the comparisons and the idempotency digest.
        source_id = str(uuid.UUID(source_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="water source not found") from None
    review = req if isinstance(req, ReviewedWaterMeasurement) else None
    if review:
        # A preliminary measurement binds its own reviewed field, source and affected farms.
        # Assignment revisions belong to the separate laboratory/approval contract.
        if field_id is not None or assignment_revision is not None:
            raise HTTPException(422, "ambiguous_water_source_scope")
        req = review.sample
        if not idem or req.quality != "measured" or req.approves_sample_id or req.rejects_sample_id:
            raise HTTPException(422, "water_source_keyed_measurement_required")
    decides = (
        req.quality in WQ_DECISION_GRADE_QUALITIES
        or req.approves_sample_id is not None
        or req.rejects_sample_id is not None
    )
    if decides and not has_permission(user, Permission.DECISION_APPROVE):
        raise HTTPException(
            status_code=403,
            detail={"error": "water_quality_decision_grade_needs_decision_approve"},
        )
    now = datetime.now(UTC)
    problem = water_quality_sample_problem(req, now)
    if problem is not None:
        raise HTTPException(status_code=422, detail={"error": problem})

    try:
        async with tenant_connection(user) as conn:
            from api.irrigation_source_binding import require_sample_scope

            if not review:
                # Legacy requests have no selected field. Check every affected farm before
                # the project-only check, then recheck grants after any idempotency wait.
                if field_id is None:
                    await require_water_source_access(conn, user, source_id)
                await require_sample_scope(
                    conn, user, source_id, field_id, assignment_revision, idem
                )

            async def check_access(result=None):
                if review:
                    await require_reviewed_source(conn, user, source_id, review)
                else:
                    await require_water_source_access(conn, user, source_id)
                if decides:
                    await require_current_specialty(conn, user, "water_quality")
                return result

            async def _work():
                await check_access()
                try:
                    result = await record_water_quality(
                        conn,
                        req,
                        tenant_id=str(user.tenant_id),
                        source_id=source_id,
                        # The person in the signed access token (the route's user is its claims).
                        actor_id=str(user.user_id),
                        now=now,
                    )
                    if review:
                        # Insertion may have waited on the database. A changed target rolls
                        # back the sample and its command together.
                        await check_access()
                        result.update(
                            field_id=review.field_id,
                            scope_digest=review.expected_scope_digest,
                            above_limit=review.above_limit,
                        )
                        return result
                    if req.rejects_sample_id is None:
                        from api.persisted_canonical_repositories import enqueue_water_projection

                        return await enqueue_water_projection(
                            conn, str(user.tenant_id), field_id, result
                        )
                    return result
                except WaterQualityRefused as refused:
                    if refused.status == 404 and refused.error == "water source not found":
                        raise HTTPException(status_code=404, detail=refused.error) from None
                    raise HTTPException(
                        status_code=refused.status, detail={"error": refused.error}
                    ) from None

            if idem:
                return await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="water_quality_sample.record",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"water_source_id": source_id},
                    # The source is part of the request: one key reused on another source is
                    # a 409 payload mismatch, never A's sample returned for B.
                    request_digest=model_digest(
                        review or req,
                        [source_id, field_id, assignment_revision] if field_id else source_id,
                    ),
                    present_replay=check_access,
                )
            return await _work()
    except HTTPException:
        raise
    except asyncpg.UndefinedColumnError as exc:
        # v312 (ion columns) not applied on this database: only a sample with ions is refused.
        raise HTTPException(
            status_code=503, detail={"error": "water_quality_ion_columns_not_migrated"}
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("تسجيل عيّنة جودة المياه", exc) from exc
