"""api/routers/devices.py — أجهزة IoT والقياسات (Devices & Telemetry)
=====================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ الخمس حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/الثوابت/المساعِدات) تبقى مُعرَّفة في
``api.main`` وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات
الاختبارات. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته
فقط (بعد تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Query

from api.device_writer import device_connection
from api.command_store import CommandStore
from api.device_models import (
    _DEVICE_ONLINE_WINDOW_MIN,
    DeviceRequest,
    TelemetryRequest,
    TelemetryTimeRejected,
    resolve_recorded_at,
    telemetry_freshness,
)
from api.idempotency import _idem_key, _idempotent, model_digest
from api.platform_runtime import (
    _db_unavailable,
    get_pool,
    require_permission,
    tenant_connection,
)

router = APIRouter()
logger = logging.getLogger("sahool.devices")


@router.post("/api/v1/devices", status_code=201)
async def register_device(
    req: DeviceRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.DEVICE_MANAGE)),
):
    """يسجّل جهاز IoT جديد في سجلّ المستأجر."""
    import uuid as _uuid

    device_id = "dev_" + _uuid.uuid4().hex[:12]
    # تحقّق غير كاسر (best-effort): إن لم يكن نوع الجهاز معرّفاً في سجلّ الأنواع
    # (api/device_registry) نُسجّل تحذيراً فقط — لا نرفض (السلوك دون تغيير). مغلّف
    # بـtry/except كي لا يكسر أيّ خطأ في السجلّ نقطة التسجيل. ربط النوع/الرفض متابعة.
    try:
        from api.device_registry import get_device_type

        if get_device_type(req.type) is None:
            logging.warning("سُجّل جهاز بنوع غير مُعرَّف في سجلّ الأنواع: %s", req.type)
    except Exception:  # noqa: BLE001 — تحذير اختياريّ لا يجوز أن يُفشل التسجيل
        # كان pass صامتاً؛ نسجّل debug للتشخيص دون تغيير السلوك (لا رفع/لا رفض).
        logging.debug("تعذّر التحقّق الاختياريّ من نوع الجهاز %s", req.type, exc_info=True)
    async with device_connection(user) as (conn, isolated):

        async def _work():
            if isolated:
                if len(req.field_id or "") > 50 or len(req.firmware_version or "") > 40:
                    raise HTTPException(
                        status_code=422, detail="Device metadata exceeds storage limits"
                    )
                if (
                    await conn.fetchval(
                        "SELECT public.r39_register_device($1,$2,$3,$4,$5,$6)",
                        str(user.tenant_id),
                        device_id,
                        req.name,
                        req.type,
                        req.field_id,
                        req.firmware_version,
                    )
                    is not True
                ):
                    raise RuntimeError("Registration unconfirmed")
            else:
                await conn.execute(
                    """INSERT INTO iot_devices
                        (device_id, tenant_id, name, type, field_id, firmware_version)
                       VALUES ($1, $2::uuid, $3, $4, $5, $6)""",
                    device_id,
                    str(user.tenant_id),
                    req.name,
                    req.type,
                    req.field_id,
                    req.firmware_version,
                )
            # نُعيد JSON ليُخزَّن كنتيجة أمر idempotent ويُعاد حرفيّاً عند الإعادة
            # (مع حفظ device_id الأصليّ) — قيم نصّيّة بحتة (قابلة للتسلسل).
            return {
                "device_id": device_id,
                "name": req.name,
                "message_ar": "سُجّل الجهاز",
            }

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            store = CommandStore(get_pool(), conn=conn)
            result = await _idempotent(
                store,
                idem,
                _work,
                command_type="device.create",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"device_id": device_id},
                request_digest=model_digest(req),
            )
            if isolated:
                saved = await store.get(idem)
                if (
                    saved is None
                    or saved.status.value != "succeeded"
                    or saved.command_type != "device.create"
                    or saved.tenant_id != str(_uuid.UUID(str(user.tenant_id)))
                    or saved.payload.get("request_digest") != model_digest(req)
                    or not isinstance(result, dict)
                    or not result.get("device_id")
                    or saved.payload.get("device_id") != result["device_id"]
                    or saved.result != result
                ):
                    raise RuntimeError("Device command completion not confirmed")
        else:
            result = await _work()
    return result


@router.get("/api/v1/devices")
async def list_devices(
    user: UserSchema = Depends(require_permission(Permission.DEVICE_VIEW)),
):
    """قائمة الأجهزة مع حالة الصحّة المحسوبة (online إن ظهر مؤخّراً)."""
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            """SELECT device_id, name, type, field_id, status, last_seen_at, firmware_version,
                      (last_seen_at IS NOT NULL
                       AND last_seen_at > NOW() - make_interval(mins => $1)) AS online
               FROM iot_devices ORDER BY type, name""",
            _DEVICE_ONLINE_WINDOW_MIN,
        )
    return [
        {
            "device_id": r["device_id"],
            "name": r["name"],
            "type": r["type"],
            "field_id": r["field_id"],
            "status": r["status"],
            "online": r["online"],
            "last_seen_at": r["last_seen_at"].isoformat()
            if r["last_seen_at"]
            else None,
            "firmware_version": r["firmware_version"],
        }
        for r in rows
    ]


@router.post("/api/v1/devices/{device_id}/telemetry", status_code=201)
async def ingest_telemetry(
    device_id: str,
    req: TelemetryRequest,
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """يبتلع قراءة من جهاز ويحدّث آخر ظهوره (= نبضة صحّة). تسجيل القراءة من
    صلاحية observation:record (العامل يدفع قراءات الميدان)."""
    # وقتٌ واحد يُحسَم مرّةً للصفّ الخامّ والملاحظة المُحوَّلة (لا NOW() هنا وnow() هناك).
    now = datetime.now(UTC)
    try:
        recorded, declared, skew_s = resolve_recorded_at(req.recorded_at, now)
    except TelemetryTimeRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    async with device_connection(user) as (conn, isolated):
        if isolated:
            if (
                len(req.sensor_type) > 40
                or len(req.unit or "") > 20
                or abs(req.value) >= 1_000_000_000_000
            ):
                raise HTTPException(
                    status_code=422, detail="Telemetry exceeds storage limits"
                )
            device = await conn.fetchrow(
                "SELECT linked_field AS field_id FROM public.r39_ingest($1,$2,$3,$4,$5,$6,$7)",
                str(user.tenant_id),
                device_id,
                req.sensor_type,
                req.value,
                req.unit,
                recorded,
                not telemetry_freshness(recorded, now, _DEVICE_ONLINE_WINDOW_MIN)[
                    "stale"
                ],
            )
            if device is None:
                raise HTTPException(status_code=404, detail="الجهاز غير مسجّل")
        else:
            device = await conn.fetchrow(
                "SELECT field_id FROM iot_devices WHERE device_id = $1", device_id
            )
            if device is None:
                raise HTTPException(status_code=404, detail="الجهاز غير مسجّل")
            await conn.execute(
                """INSERT INTO device_telemetry
                    (tenant_id, device_id, sensor_type, value, unit, recorded_at)
                   VALUES ($1::uuid, $2, $3, $4, $5, $6)""",
                str(user.tenant_id),
                device_id,
                req.sensor_type,
                req.value,
                req.unit,
                recorded,
            )
            # القراءة = نبضة صحّة **حين تكون حديثة** (نافذة «online» نفسها): قراءةٌ مؤرَّخةٌ
            # قديمة (رفعُ مخزونٍ مؤجَّل) لا تجعل جهازاً صامتاً «online».
            if not telemetry_freshness(recorded, now, _DEVICE_ONLINE_WINDOW_MIN)[
                "stale"
            ]:
                await conn.execute(
                    "UPDATE iot_devices SET last_seen_at = NOW(), status = 'online' "
                    "WHERE device_id = $1",
                    device_id,
                )

    # SENSOR-TELEMETRY-INGEST-REACHES-NO-AGRONOMIC-CONSUMER-01: `device_telemetry` لا يقرؤه
    # حكمٌ زراعيّ — كلُّ مستهلكي رطوبة التربة يقرؤون `soil_observations`. تُحوَّل القراءةُ
    # إلى **مالكِ** ذلك الجدول (`soil-service`) لا تُكتَب من هنا، فالمنصّةُ قارئةٌ بالعقد.
    agronomic = await _forward_agronomic_reading(
        user, device_id, device["field_id"], req, recorded, declared, skew_s
    )

    # الردُّ يقول ما بلغ وما لم يبلغ. «سُجّلت القراءة» وحدَها كانت **صادقةً حرفيّاً وكاذبةً
    # دلاليّاً**: القراءةُ سُجِّلت في جدولٍ لا يقرؤه قرار، فيبقى الدافعُ واثقاً بأنّها
    # تُستعمَل. الرفضُ كان سيُعلِمه فوراً؛ فالقبولُ يجب أن يُعلِمه بحدوده.
    body = {"device_id": device_id, "message_ar": "سُجّلت القراءة"}
    if skew_s > 0:
        body["device_clock_skew_s"] = round(skew_s, 3)
    if agronomic is not None:
        body["agronomic_path"] = agronomic
    return body


async def _forward_agronomic_reading(
    user, device_id: str, field_id, req, recorded, declared=True, skew_s=0.0
):
    """يُحوّل القراءةَ الزراعيّة إلى مالكِ `soil_observations`، ويُعيد نتيجةً مُسمّاة.

    يُعيد ``None`` حين لا تكون القراءةُ زراعيّةً أصلاً — فلا يُقحَم مفتاحٌ يوحي بمسارٍ
    لا وجودَ له لقراءةِ بطّاريّةٍ أو حرارةِ جهاز.
    """
    from api.soil_evidence_bridge import AGRONOMIC_PROPERTIES, forward_observation

    if req.sensor_type not in AGRONOMIC_PROPERTIES:
        return None
    if not field_id:
        # جهازٌ بلا حقل: لا مستهلكَ زراعيَّ يمكن أن تبلغه القراءة. يُقال، لا يُفترَض.
        return {"reached": False, "reason": "device_not_linked_to_field"}
    try:
        return await forward_observation(
            tenant_id=str(user.tenant_id),
            field_id=str(field_id),
            device_id=device_id,
            property_name=req.sensor_type,
            value=req.value,
            unit=req.unit,
            observed_at=recorded,
            depth_from_cm=req.depth_from_cm,
            depth_to_cm=req.depth_to_cm,
            calibration_id=req.calibration_id,
            message_id=req.message_id,
            observed_at_declared=declared,
            quality_flags=["device_clock_skew"] if skew_s > 0 else None,
        )
    except Exception as exc:  # noqa: BLE001 — الابتلاعُ الصامتُ هو صنفُ الفجوة نفسِه
        logger.warning("soil observation forward failed", exc_info=True)
        return {"reached": False, "reason": f"forward_error:{type(exc).__name__}"}


@router.get("/api/v1/devices/{device_id}/telemetry")
async def list_telemetry(
    device_id: str,
    limit: int = Query(100, ge=1, le=1000),
    user: UserSchema = Depends(require_permission(Permission.DEVICE_VIEW)),
):
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            """SELECT sensor_type, value, unit, recorded_at
               FROM device_telemetry WHERE device_id = $1
               ORDER BY recorded_at DESC LIMIT $2""",
            device_id,
            limit,
        )
    now = datetime.now(UTC)
    return [
        {
            "sensor_type": r["sensor_type"],
            "value": float(r["value"]),
            "unit": r["unit"],
            "recorded_at": r["recorded_at"].isoformat() if r["recorded_at"] else None,
            # عمر القراءة وقِدمها من الخادم بنافذة «online» نفسها — فلا تُعرَض قراءةٌ قديمة كحيّة.
            **telemetry_freshness(r["recorded_at"], now, _DEVICE_ONLINE_WINDOW_MIN),
        }
        for r in rows
    ]


@router.get("/api/v1/devices/fleet-health")
async def devices_fleet_health(
    user: UserSchema = Depends(require_permission(Permission.DEVICE_VIEW)),
):
    """صحّة أسطول الأجهزة — كشف استباقي للأجهزة الصامتة مرتّباً بالخطورة.

    يُكمّل GET /devices (العرض) بإنذار استباقي: أيّ جهاز صامت، ما خطورته، هل
    يعتمده حقل نشط. مُستلهَم من مبدأ MDM (الإنذار المبكر). RLS عبر tenant_connection.
    """
    from api.fleet_health import DeviceHealthRecord, assess_fleet

    rows: list = []
    active_fields: set[str] = set()
    try:
        async with tenant_connection(user) as conn:
            devs = await conn.fetch(
                """SELECT device_id, name, type, field_id,
                          EXTRACT(EPOCH FROM (NOW() - last_seen_at)) / 60 AS mins_since
                   FROM iot_devices"""
            )
            for d in devs:
                rows.append(
                    DeviceHealthRecord(
                        device_id=d["device_id"],
                        name=d["name"],
                        device_type=d["type"],
                        field_id=str(d["field_id"])
                        if d["field_id"] is not None
                        else None,
                        minutes_since_seen=(
                            float(d["mins_since"])
                            if d["mins_since"] is not None
                            else None
                        ),
                    )
                )
            import asyncpg as _asyncpg  # لتضييق الالتقاط على غياب الجدول فقط

            try:
                # SAVEPOINT يعزل فشل الاستعلام الاختياري عن المعاملة الخارجيّة (RLS)،
                # فلا يُجهضها غياب الجدول (نمط _emit_domain_event نفسه).
                async with conn.transaction():
                    af = await conn.fetch(
                        # v10 lifecycle: a standing crop exists from planting until harvest.
                        # CREATED/PREPARED and HARVESTED/POST_HARVEST do not qualify.
                        """SELECT DISTINCT field_id FROM field_lifecycle
                           WHERE current_stage IN ('PLANTED', 'GROWING', 'MATURE')"""
                    )
                    active_fields = {str(r["field_id"]) for r in af if r["field_id"]}
            except _asyncpg.UndefinedTableError:
                # غياب جدول دورة الحياة لا يكسر المراقبة (يسقط رفع الحرجيّة فقط).
                # أيّ خطأ DB آخر (صلاحيّة/SQL/انقطاع) يُترك ليُترجَم إلى 503 خارجيّاً
                # بدل إخفائه بصمت وإعطاء «صحّة» مضلّلة.
                active_fields = set()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("صحّة الأسطول", e) from e

    return assess_fleet(rows, active_field_ids=active_fields)
