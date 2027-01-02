"""api/routers/devices.py — أجهزة IoT والقياسات (Devices & Telemetry)
=====================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

استقبال قراءة مفردة أو دفعة على المسار ذاته، وحفظها ضمن نطاق الجهاز المسجّل.

الاعتماديّات المشتركة (التبعيات/النماذج/الثوابت/المساعِدات) تبقى مُعرَّفة في
``api.main`` وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات
الاختبارات. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته
فقط (بعد تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from decimal import Decimal

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.sensor_intake import BOUND_CHANNELS, concentration_type, ingest_reading
from fastapi import APIRouter, Depends, HTTPException, Query

from api.command_store import CommandStore
from api.device_models import (
    _DEVICE_ONLINE_WINDOW_MIN,
    DeviceRequest,
    TelemetryBatch,
    TelemetryRequest,
    TelemetryTimeRejected,
    resolve_recorded_at,
    telemetry_freshness,
)
from api.device_registry import device_command
from api.farm_scope import (
    ON_VISIBLE_DEVICE,
    on_visible_field,
    refuse_ungranted_field,
    refuse_ungranted_row,
)
from api.idempotency import _idem_key, _idempotent, model_digest, request_digest
from api.platform_runtime import _db_unavailable, get_pool, require_permission, tenant_connection

router = APIRouter()
logger = logging.getLogger("sahool.devices")

_DEVICE_FIELD = "SELECT field_id FROM iot_devices WHERE device_id = $1"
_NO_DEVICE = "الجهاز غير مسجّل"
# A reading names its device only; the device names the field.
_ON_VISIBLE_READING = (
    on_visible_field(
        "(SELECT d.field_id FROM iot_devices d WHERE d.device_id = device_telemetry.device_id)"
    )
    + " AND (device_telemetry.field_id IS NULL OR "
    + on_visible_field("device_telemetry.field_id")
    + ")"
)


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
    async with tenant_connection(user) as conn:
        await refuse_ungranted_field(conn, user, req.field_id)

        async def _work():
            action = "register_bound" if req.outlet_id or req.tree_id else "register"
            receipt = await device_command(
                conn, user.tenant_id, action, device_id, req.model_dump()
            )
            # نُعيد JSON ليُخزَّن كنتيجة أمر idempotent ويُعاد حرفيّاً عند الإعادة
            # (مع حفظ device_id الأصليّ) — قيم نصّيّة بحتة (قابلة للتسلسل).
            return {
                "device_id": device_id,
                "name": req.name,
                "message_ar": "سُجّل الجهاز",
                **({"binding": receipt["binding"]} if action == "register_bound" else {}),
            }

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="device.create",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"device_id": device_id},
                # Preserve the pre-v356 digest when replaying an offline registration.
                request_digest=model_digest(req)
                if req.outlet_id or req.tree_id
                else request_digest(
                    req.model_dump(mode="json", exclude={"outlet_id", "tree_id", "channel_max_cm"})
                ),
            )
        else:
            result = await _work()
    return result


def _surveyed_point(raw: str, tenant_id: str, field_id: str | None, device_id: str):
    """The recorded place of this device in this field, or None. ``height_m`` is above ground."""
    try:
        point = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(point, dict)
        or point.get("verified") is not True
        or point.get("crs") != "EPSG:4326"
        or not field_id
        or point.get("tenant_id") != tenant_id
        or point.get("field_id") != field_id
        or point.get("device_id") != device_id
    ):
        return None
    lat, lon, height = (point.get(k) for k in ("lat", "lon", "height_m"))
    try:
        if not all(type(v) in (float, int) and math.isfinite(v) for v in (lat, lon, height)):
            return None
    except OverflowError:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180 and height > 0):
        return None
    return {"lat": lat, "lon": lon, "height_m": height}


def _survey_boundary(raw: str | None):
    """The stored boundary as it is: nothing closed, repaired or dropped to make a point fit."""
    from shapely.errors import ShapelyError
    from shapely.geometry import shape
    from shapely.prepared import prep

    try:
        geo = json.loads(raw or "null")
        if not isinstance(geo, dict) or geo.get("crs", "EPSG:4326") != "EPSG:4326":
            return None
        coords = geo.get("coordinates")
        parts = {"Polygon": [coords], "MultiPolygon": coords}.get(geo.get("type"))
        if not parts or not all(parts):
            return None
        for ring in (ring for polygon in parts for ring in polygon):
            if len(ring) < 4 or ring[0] != ring[-1]:
                return None
            for lon, lat in ring:
                if type(lon) not in (float, int) or type(lat) not in (float, int):
                    return None
                if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                    return None
            # A field does not span half the globe: this ring crosses the date line.
            if max(at[0] for at in ring) - min(at[0] for at in ring) >= 180:
                return None
        geom = shape(geo)
        return prep(geom) if geom.is_valid and not geom.is_empty else None
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, ShapelyError):
        return None


async def _boundaries(conn, rows, tenant_id: str) -> dict:
    """The boundary of each field that has a device with a record: read once, not per device."""
    wanted = {r["field_id"] for r in rows if r["installation"] not in (None, "null")} - {None}
    if not wanted:
        return {}
    found = await conn.fetch(
        "SELECT field_id, geometry::text AS geometry FROM fields"
        " WHERE field_id = ANY($1::text[]) AND tenant_id = $2::uuid",
        sorted(wanted),
        tenant_id,
    )
    return {f["field_id"]: _survey_boundary(f["geometry"]) for f in found}


def _installation(row, tenant_id: str, boundaries: dict) -> dict:
    """``refused`` tells a record that does not fit this field from a device without a record."""
    from shapely.geometry import Point

    if row["installation"] in (None, "null"):
        return {"installation": None, "installation_refused": False}
    field_id = row["field_id"]
    point = _surveyed_point(row["installation"], tenant_id, field_id, row["device_id"])
    if point:
        boundary = boundaries.get(field_id)
        if boundary is None or not boundary.covers(Point(point["lon"], point["lat"])):
            point = None
    return {"installation": point, "installation_refused": point is None}


def _binding(row):
    binding = json.loads(row.get("binding") or "null")
    if isinstance(binding, dict) and row["field_id"] and binding.get("field_id") == row["field_id"]:
        return {
            "binding": {
                key: binding[key]
                for key in ("field_id", "outlet_id", "tree_id", "channel_max_cm")
                if key in binding
            }
        }
    return {}


@router.get("/api/v1/devices")
async def list_devices(
    user: UserSchema = Depends(require_permission(Permission.DEVICE_VIEW)),
    include_installation: bool = False,
):
    """قائمة الأجهزة مع حالة الصحّة المحسوبة (online إن ظهر مؤخّراً)."""
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            f"""SELECT device_id, name, type, field_id, status, last_seen_at, firmware_version,
                      (last_seen_at IS NOT NULL
                       AND last_seen_at > clock_timestamp() - make_interval(mins => $1)) AS online,
                      (metadata -> 'telemetry_binding')::text AS binding,
                      CASE WHEN $2 THEN (metadata -> 'installation')::text END AS installation
               FROM iot_devices WHERE {ON_VISIBLE_DEVICE} ORDER BY type, name""",
            _DEVICE_ONLINE_WINDOW_MIN,
            include_installation,
        )
        tenant_id = str(user.tenant_id)
        boundaries = await _boundaries(conn, rows, tenant_id) if include_installation else {}
    return [
        {
            "device_id": r["device_id"],
            "name": r["name"],
            "type": r["type"],
            "field_id": r["field_id"],
            "status": r["status"],
            **_binding(r),
            "online": r["online"],
            "last_seen_at": r["last_seen_at"].isoformat() if r["last_seen_at"] else None,
            "firmware_version": r["firmware_version"],
            **(_installation(r, tenant_id, boundaries) if include_installation else {}),
        }
        for r in rows
    ]


def _instrument_reading(req, tenant_id, field_id, device_id, channel):
    if not field_id or not req.unit or not req.recorded_at:
        raise HTTPException(422, "يلزم حقل مسجّل ووحدة ووقت قياس")
    reading = ingest_reading(
        tenant_id=str(tenant_id),
        field_id=field_id,
        device_id=device_id,
        sensor_type=channel,
        value=req.value,
        unit=req.unit,
        timestamp_iso=req.recorded_at,
        outlet_id=req.outlet_id,
        tree_id=req.tree_id,
        fruit_id=req.fruit_id,
        stage=req.stage,
    )
    if not reading.accepted:
        raise HTTPException(422, reading.rejection_reason_ar)
    if abs(req.value) >= 10**12 or Decimal(str(req.value)).normalize().as_tuple().exponent < -4:
        raise HTTPException(422, "دقة أو مقدار القياس خارج سعة التخزين")
    return reading.observation


def _batch_row(req, now, tenant_id, field_id, device_id, digests):
    from api.soil_evidence_bridge import idempotency_key

    try:
        recorded, _, _ = resolve_recorded_at(req.recorded_at, now, require_offset=True)
    except TelemetryTimeRejected as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    sensor = req.sensor_type.strip().lower()
    channel = concentration_type(sensor) or (sensor if sensor in BOUND_CHANNELS else None)
    context = {
        k: getattr(req, k)
        for k in ("outlet_id", "tree_id", "fruit_id", "stage")
        if getattr(req, k) is not None
    }
    if sensor in BOUND_CHANNELS and req.depth_from_cm is not None:
        raise HTTPException(422, "عمق التربة لا يخص مقياس المخرج أو الشجرة")
    if context and sensor not in BOUND_CHANNELS:
        raise HTTPException(422, "موضع القياس لا يطابق نوع المستشعر")
    if channel:
        obs = _instrument_reading(req, tenant_id, field_id, device_id, channel)
        req = req.model_copy(
            update={"sensor_type": channel, "unit": obs["unit"], "value": abs(req.value)}
        )
    elif abs(req.value) >= 10**12 or round(req.value, 4) != req.value:
        raise HTTPException(422, "دقة أو مقدار القياس خارج سعة التخزين")
    if sensor == "soil_moisture":
        from api.soil_telemetry import pick_latest_soil_moisture

        moisture = pick_latest_soil_moisture(
            [{"value": req.value, "unit": req.unit, "recorded_at": recorded}]
        )
        if not moisture or not moisture.unit_declared or req.sensor_type != sensor:
            raise HTTPException(422, "يلزم تحديد نوع رطوبة التربة ووحدتها ومداها الصحيح")
    if sensor == "soil_temperature":
        from core.sensor_intake import normalize_values

        if req.unit not in ("degC", "°C") or req.sensor_type != sensor:
            raise HTTPException(422, "يلزم تحديد حرارة التربة بالدرجة المئوية")
        try:
            normalize_values("S2", {"value": req.value})
        except (ValueError, OverflowError):
            raise HTTPException(422, "حرارة التربة خارج النطاق") from None
    # Keep the v346 key/digest for ordinary measurements. Stage is an annotation
    # on this reading, not a way to turn a conflicting value into a new reading.
    name = req.sensor_type
    if req.fruit_id:
        name += "|fruit=" + req.fruit_id
    key = idempotency_key(
        device_id=device_id,
        property_name=name,
        observed_at=recorded,
        depth_from_cm=req.depth_from_cm,
        depth_to_cm=req.depth_to_cm,
        channel_id=req.channel_id,
    )
    # Bounded by packet size. Repeated samples share a fingerprint, never an identity.
    # repr keeps the legacy JSON distinction between 0.0 and -0.0 on replay.
    fingerprint = (req.unit, repr(req.value), req.calibration_id, tuple(context.items()))
    if fingerprint not in digests:
        material = [req.unit, req.value, req.calibration_id]
        if context:
            material.append(context)
        digests[fingerprint] = request_digest(material)
    row = {
        "sensor_type": req.sensor_type,
        "value": req.value,
        "recorded_at": recorded.isoformat(),
        "measurement_key": key,
        "measurement_digest": digests[fingerprint],
    }
    for k in ("unit", "depth_from_cm", "depth_to_cm", "calibration_id", "channel_id", "message_id"):
        if (value := getattr(req, k)) is not None:
            row[k] = value
    if context:
        row["sensor_context"] = context
    return row, recorded


async def _ingest_batch(user, device_id, readings, now):
    """Atomic raw receipts, then the same independent soil-owner acknowledgement as v346."""
    from api.soil_evidence_bridge import AGRONOMIC_PROPERTIES

    rows, soils, digests = {}, {}, {}
    async with tenant_connection(user) as conn:
        await refuse_ungranted_row(conn, user, _DEVICE_FIELD, device_id, _NO_DEVICE)
        device = await conn.fetchrow(_DEVICE_FIELD, device_id)
        if device is None:
            raise HTTPException(404, _NO_DEVICE)
        field = device["field_id"]
        for index, reading in enumerate(readings):
            row, stamp = _batch_row(reading, now, user.tenant_id, field, device_id, digests)
            key = row["measurement_key"]
            if key in rows:
                if rows[key]["measurement_digest"] != row["measurement_digest"]:
                    raise HTTPException(409, "measurement_identity_conflict")
                continue
            rows[key] = row
            if row["sensor_type"] in AGRONOMIC_PROPERTIES:
                soils[key] = (index, reading, stamp)
        # Each soil reading needs an independent owner request after committing the receipt.
        if len(soils) > 16:
            raise HTTPException(422, "الحد الأقصى لقراءات التربة في الدفعة 16")
        proof = await device_command(
            conn,
            user.tenant_id,
            "batch",
            device_id,
            {
                "field_id": field,
                "received_at": now.isoformat(),
                "readings": list(rows.values()),
            },
        )
        added = proof.get("inserted")
        if type(added) is not int or not 0 <= added <= len(rows):
            raise HTTPException(503, "device_receipt_missing")
        received = proof.get("received") or {}
        if added < len(rows) and set(received) != rows.keys():
            raise HTTPException(503, "device_receipt_missing")
    result = {
        "device_id": device_id,
        "inserted_count": added,
        "duplicate_count": len(readings) - added,
    }
    if soils:
        result["agronomic_paths"] = []
        for key, (index, reading, stamp) in soils.items():
            first = datetime.fromisoformat(received[key]) if received else now
            status = await _forward_agronomic_reading(
                user, device_id, field, reading, stamp, True, (stamp - first).total_seconds(), first
            )
            result["agronomic_paths"].append({"index": index, **status})
    return result


@router.post("/api/v1/devices/{device_id}/telemetry", status_code=201)
async def ingest_telemetry(
    device_id: str,
    req: TelemetryRequest | TelemetryBatch,
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """يبتلع قراءة من جهاز ويحدّث آخر ظهوره (= نبضة صحّة). تسجيل القراءة من
    صلاحية observation:record (العامل يدفع قراءات الميدان)."""
    # وقتٌ واحد يُحسَم مرّةً للصفّ الخامّ والملاحظة المُحوَّلة (لا NOW() هنا وnow() هناك).
    now = datetime.now(UTC)
    if isinstance(req, TelemetryBatch):
        return await _ingest_batch(user, device_id, req.readings, now)
    if req.sensor_type.strip().lower() in BOUND_CHANNELS:
        receipt = await _ingest_batch(user, device_id, [req], now)
        body = {"device_id": device_id, "message_ar": "سُجّلت القراءة", "decision_eligible": False}
        if receipt["duplicate_count"]:
            body["duplicate"] = True
        return body
    if req.outlet_id or req.tree_id or req.fruit_id or req.stage:
        raise HTTPException(422, "موضع القياس لا يطابق نوع المستشعر")
    try:
        recorded, declared, skew_s = resolve_recorded_at(req.recorded_at, now)
    except TelemetryTimeRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    async with tenant_connection(user) as conn:
        await refuse_ungranted_row(conn, user, _DEVICE_FIELD, device_id, _NO_DEVICE)
        device = await conn.fetchrow(_DEVICE_FIELD, device_id)
        if device is None:
            raise HTTPException(status_code=404, detail=_NO_DEVICE)
        from api.soil_evidence_bridge import conflict_key, idempotency_key

        # Automatic air/water concentrations use the device owner, never a manual source.
        # Normalize before generating the key AND the digest to make alias retries stable.
        channel = concentration_type(req.sensor_type)
        if channel:
            observation = _instrument_reading(
                req, user.tenant_id, device["field_id"], device_id, channel
            )
            req = req.model_copy(
                update={
                    "sensor_type": channel,
                    "unit": observation["unit"],
                    "value": abs(req.value),
                }
            )

        key = idempotency_key(
            device_id=device_id,
            property_name=req.sensor_type,
            observed_at=recorded,
            message_id=None if declared else req.message_id,
            depth_from_cm=req.depth_from_cm,
            depth_to_cm=req.depth_to_cm,
            channel_id=req.channel_id,
        )
        digest = request_digest([req.unit, req.value, req.calibration_id])
        field_id = device["field_id"]

        proof = await device_command(
            conn,
            user.tenant_id,
            "reading",
            device_id,
            {
                **req.model_dump(),
                "field_id": field_id,
                "recorded_at": recorded.isoformat(),
                "received_at": now.isoformat(),
                "recorded_at_declared": declared,
                "measurement_key": key,
                "measurement_digest": digest,
                "conflict_key": conflict_key(key, digest),
            },
        )
        duplicate, conflict = proof["duplicate"], proof["conflict"]
        # Repeats use the original time and field, even after moving the device.
        recorded = datetime.fromisoformat(proof["recorded_at"])
        received_at = datetime.fromisoformat(proof["received_at"])
        field_id = proof["field_id"]
        skew_s = (recorded - received_at).total_seconds()

    # SENSOR-TELEMETRY-INGEST-REACHES-NO-AGRONOMIC-CONSUMER-01: `device_telemetry` لا يقرؤه
    # حكمٌ زراعيّ — كلُّ مستهلكي رطوبة التربة يقرؤون `soil_observations`. تُحوَّل القراءةُ
    # إلى **مالكِ** ذلك الجدول (`soil-service`) لا تُكتَب من هنا، فالمنصّةُ قارئةٌ بالعقد.
    agronomic = await _forward_agronomic_reading(
        user, device_id, field_id, req, recorded, declared, skew_s, received_at, conflict
    )

    # الردُّ يقول ما بلغ وما لم يبلغ. «سُجّلت القراءة» وحدَها كانت **صادقةً حرفيّاً وكاذبةً
    # دلاليّاً**: القراءةُ سُجِّلت في جدولٍ لا يقرؤه قرار، فيبقى الدافعُ واثقاً بأنّها
    # تُستعمَل. الرفضُ كان سيُعلِمه فوراً؛ فالقبولُ يجب أن يُعلِمه بحدوده.
    body = {"device_id": device_id, "message_ar": "سُجّلت القراءة"}
    if channel:
        body["concentration"] = {
            "observable_id": observation["observable_id"],
            "unit": req.unit,
            "source": "device_telemetry",
            "calibration": "declared_unverified" if req.calibration_id else "missing",
            "decision_eligible": False,
        }
    if duplicate:
        body["duplicate"] = True
    if conflict:
        body["measurement_conflict"] = True
        body["message_ar"] = (
            "سُجّلت القراءة، وللمجسّ نفسه قراءةٌ أخرى مختلفة بالوقت والعمق نفسيهما. إن كان للجهاز أكثر من "
            "مجسّ فأرسل رقم القناة (channel_id)."
        )
    if skew_s > 0:
        body["device_clock_skew_s"] = round(skew_s, 3)
    if agronomic is not None:
        body["agronomic_path"] = agronomic
    return body


async def _forward_agronomic_reading(
    user,
    device_id: str,
    field_id,
    req,
    recorded,
    declared=True,
    skew_s=0.0,
    received_at=None,
    conflict=False,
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
    if conflict:
        return {"reached": False, "reason": "measurement_identity_conflict"}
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
            channel_id=req.channel_id,
            message_id=req.message_id,
            telemetry_received_at=received_at,
            observed_at_declared=declared,
            quality_flags=["device_clock_skew"] if skew_s > 0 else None,
        )
    except Exception as exc:  # noqa: BLE001 — الابتلاعُ الصامتُ هو صنفُ الفجوة نفسِه
        logger.warning("soil observation forward failed", exc_info=True)
        return {"reached": False, "reason": f"forward_error:{type(exc).__name__}"}


async def _fruit_growth(conn, device_id, rows):
    """Use the nearest earlier observation of the same fruit, including outside this page."""
    keys = [
        r["measurement_key"]
        for r in rows
        if r["sensor_type"] == "fruit_diameter" and r["sensor_context"]
    ]
    if not keys:
        return {}
    pairs = await conn.fetch(
        """SELECT m.measurement_key, m.value - prev.value AS delta_mm,
                  m.recorded_at - prev.recorded_at AS elapsed, prev.recorded_at,
                  prev.sensor_context->>'stage' AS previous_stage
             FROM device_telemetry m
             CROSS JOIN LATERAL (
                 SELECT p.value,p.recorded_at,p.sensor_context FROM device_telemetry p
                  WHERE p.tenant_id=m.tenant_id AND p.device_id=m.device_id AND p.field_id=m.field_id
                    AND p.sensor_type='fruit_diameter' AND p.unit=m.unit
                    AND p.channel_id IS NOT DISTINCT FROM m.channel_id
                    AND p.calibration_id IS NOT DISTINCT FROM m.calibration_id
                    AND p.sensor_context->>'tree_id'=m.sensor_context->>'tree_id'
                    AND p.sensor_context->>'fruit_id'=m.sensor_context->>'fruit_id'
                    AND p.recorded_at<m.recorded_at
                  ORDER BY p.recorded_at DESC LIMIT 1
             ) prev
            WHERE m.device_id=$1 AND m.measurement_key=ANY($2::text[])
              AND m.sensor_type='fruit_diameter' AND m.unit='mm' AND m.recorded_at<=clock_timestamp()""",
        device_id,
        keys,
    )
    return {
        r["measurement_key"]: {
            "previous_at": r["recorded_at"].isoformat(),
            "previous_stage": r["previous_stage"],
            "delta_mm": float(r["delta_mm"]),
            "mm_per_day": round(float(r["delta_mm"]) * 86400 / r["elapsed"].total_seconds(), 6),
        }
        for r in pairs
    }


def _sensor_context(row, growth):
    if not row.get("sensor_context"):
        return {}
    context = json.loads(row["sensor_context"])
    result = {"sensor_context": context, "decision_eligible": False}
    if row["sensor_type"] == "fruit_diameter":
        result["growth"] = growth.get(row["measurement_key"])
    return result


@router.get("/api/v1/devices/{device_id}/telemetry")
async def list_telemetry(
    device_id: str,
    limit: int = Query(100, ge=1, le=1000),
    user: UserSchema = Depends(require_permission(Permission.DEVICE_VIEW)),
):
    from api.soil_evidence_bridge import CONFLICT_KEY_PREFIX

    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            f"""SELECT device_id, sensor_type, value, unit, recorded_at, received_at,
                      depth_from_cm, depth_to_cm, channel_id, calibration_id, message_id,
                      recorded_at_declared, measurement_key,
                      CASE WHEN sensor_type IN ('sap_flow','fruit_diameter','gate_position','channel_level')
                           THEN to_jsonb(device_telemetry)->>'sensor_context' END AS sensor_context
               FROM device_telemetry WHERE device_id = $1 AND {_ON_VISIBLE_READING}
               ORDER BY recorded_at DESC, COALESCE(measurement_key LIKE 'dup\\_%', FALSE),
                        telemetry_id DESC LIMIT $2""",
            device_id,
            limit,
        )
        growth = await _fruit_growth(conn, device_id, rows)
        # The log keeps what the device sent. Whether its observation was replaced since is written
        # with the soil owner's record, under the same key.
        replaced = {
            r["idempotency_key"]
            for r in await conn.fetch(
                """SELECT o.idempotency_key FROM soil_observations o
                   JOIN soil_observation_supersessions s
                     ON s.tenant_id = o.tenant_id AND s.superseded_observation_id = o.observation_id
                   WHERE o.tenant_id = $1::uuid AND o.idempotency_key = ANY($2::text[])""",
                str(user.tenant_id),
                [r["measurement_key"] for r in rows if r["measurement_key"]],
            )
        }

    now = datetime.now(UTC)
    return [
        {
            "device_id": r["device_id"],
            "sensor_type": r["sensor_type"],
            "measurement_key": r["measurement_key"],
            **_sensor_context(r, growth),
            # Another value of a reading already kept: listed after it when both name one instant.
            "measurement_conflict": (r["measurement_key"] or "").startswith(CONFLICT_KEY_PREFIX),
            # None: a reading from before the stored keys. The depth and message its observation was
            # recorded with were not kept, so neither answer would be certain.
            "measurement_superseded": (
                r["measurement_key"] in replaced if r["measurement_key"] else None
            ),
            "received_at": r["received_at"].isoformat(),
            "recorded_at_declared": r["recorded_at_declared"],
            "channel_id": r["channel_id"],
            "calibration_id": r["calibration_id"],
            "message_id": r["message_id"],
            "depth_from_cm": float(r["depth_from_cm"]) if r["depth_from_cm"] is not None else None,
            "depth_to_cm": float(r["depth_to_cm"]) if r["depth_to_cm"] is not None else None,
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
                f"""SELECT device_id, name, type, field_id,
                          EXTRACT(EPOCH FROM (NOW() - last_seen_at)) / 60 AS mins_since
                   FROM iot_devices WHERE {ON_VISIBLE_DEVICE}"""
            )
            for d in devs:
                rows.append(
                    DeviceHealthRecord(
                        device_id=d["device_id"],
                        name=d["name"],
                        device_type=d["type"],
                        field_id=str(d["field_id"]) if d["field_id"] is not None else None,
                        minutes_since_seen=(
                            float(d["mins_since"]) if d["mins_since"] is not None else None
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
