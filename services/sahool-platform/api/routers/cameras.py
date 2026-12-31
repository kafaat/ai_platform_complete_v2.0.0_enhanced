"""معاينة كاميرا حقل أو تسجيلها صراحةً في سجل الأجهزة، وتوثيق لقطة ميدانية."""

from __future__ import annotations

from uuid import NAMESPACE_URL, UUID, uuid5

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Request

from api.api_models import RegisterCameraRequest, SnapshotEvidenceRequest, refuse_unbound_advice
from api.command_store import CommandStore
from api.device_registry import device_command
from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.field_cameras import (
    CameraSnapshot,
    link_snapshot_as_evidence,
    register_camera,
)
from api.idempotency import _idempotent, model_digest
from api.platform_runtime import _db_unavailable, get_pool, require_permission, tenant_connection

router = APIRouter()


async def _camera_field(conn, user, field_id):
    await require_server_farm_scope(conn, user, refresh=True)
    farm = await conn.fetchval(
        "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        user.tenant_id,
        field_id,
    )
    if not farm or not allowed_on_server_farm(user, Permission.DEVICE_MANAGE, farm):
        raise HTTPException(404, "الحقل غير متاح")


async def _store_camera(req, user, preview):
    tenant = str(UUID(str(user.tenant_id)))
    # v346 accepts only dev_<12 hex>. Bind the tenant's camera ID to a stable
    # registration command. A new field or description conflicts on the same key.
    key = uuid5(NAMESPACE_URL, f"sahool.camera:{tenant}:{req.camera_id}")
    device_id = "dev_" + key.hex[:12]
    receipt = {
        **preview,
        "persisted": True,
        "tenant_id": tenant,
        "device_id": device_id,
        "device_type": "camera",
    }
    async with tenant_connection(user) as conn:
        await _camera_field(conn, user, req.field_id)

        async def register():
            await device_command(
                conn,
                tenant,
                "register",
                device_id,
                {"name": req.name_ar, "type": "camera", "field_id": req.field_id},
            )
            return receipt

        result = await _idempotent(
            CommandStore(get_pool(), conn=conn),
            str(key),
            register,
            command_type="camera.register",
            source="web",
            actor_id=str(user.user_id),
            tenant_id=tenant,
            request_digest=model_digest(req),
            payload={"camera_id": req.camera_id, "device_id": device_id, "field_id": req.field_id},
        )
        # A concurrent registration may have held this transaction at the key.
        # Recheck grants and the live assignment even on a successful replay.
        await _camera_field(conn, user, req.field_id)
        if result != receipt or not await conn.fetchval(
            """SELECT 1 FROM iot_devices
               WHERE tenant_id=$1::uuid AND device_id=$2 AND field_id=$3
                 AND type='camera' AND name=$4""",
            tenant,
            device_id,
            req.field_id,
            req.name_ar,
        ):
            raise HTTPException(409, "تعذّر تأكيد تسجيل الكاميرا في الحقل")
        return result


@router.post("/api/v1/cameras/register")
async def cameras_register(
    request: Request,
    req: RegisterCameraRequest,
    user: UserSchema = Depends(require_permission(Permission.DEVICE_MANAGE)),
):
    """معاينة فقط افتراضيًا. persist=true يحفظ جهاز الكاميرا دون تشغيله."""
    try:
        preview = register_camera(
            req.camera_id,
            req.field_id,
            req.name_ar,
            req.camera_type,
            lat=req.lat,
            lon=req.lon,
            capture_interval_min=req.capture_interval_min,
            note_ar=req.note_ar,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if not req.persist:
        return preview
    tenants = request.headers.getlist("x-tenant-id")
    if tenants and tenants != [str(user.tenant_id)]:
        raise HTTPException(403, "سياق المستأجر غير مطابق")
    await refuse_unbound_advice(req.model_dump())
    try:
        return await _store_camera(req, user, preview)
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("تسجيل الكاميرا", exc) from exc


@router.post("/api/v1/cameras/snapshot-evidence")
def cameras_snapshot_evidence(
    req: SnapshotEvidenceRequest,
    user: UserSchema = Depends(require_permission(Permission.DEVICE_MANAGE)),
):
    """يحوّل لقطة كاميرا إلى قرينة ميدانيّة (field_obs) للتظافر — لا تشخيص آلي."""
    snap = CameraSnapshot(
        snapshot_id=req.snapshot_id,
        camera_id=req.camera_id,
        field_id=req.field_id,
        media_uri=req.media_uri,
        captured_at=req.captured_at,
        linked_pin_id=req.linked_pin_id,
        note_ar=req.note_ar,
    )
    return link_snapshot_as_evidence(snap)
