"""api/routers/observations.py — تسجيل المشاهدات (Field Observations)
====================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

عقد المشاهدات القديم محفوظ؛ أضيف مظروف إفادة الري المرتبطة بالمهمة إلى المسار نفسه.
لا يضيف المظروف مساراً، ولا يحوّل المشاهدة إلى اعتماد ري أو قيد مياه.

الدوالّ/الثوابت النقيّة (``core.offline_first``) تُستورَد مباشرةً من وحدتها — وهي
نفس الكائنات التي يستوردها ``main`` (يبقى استخدامها هناك في ``/api/v1/sync`` فلا
يتيتّم استيرادها). أمّا التبعيات/النماذج وطابور المزامنة المُعرَّفة في ``main``
(``ObservationRequest``/``UserSchema``/``_OFFLINE_QUEUE``) فتبقى هناك وتُستورَد من
``api.main`` حفظاً لـ``_rebuild_pydantic_models`` واستيرادات الاختبارات. لتفادي
الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد تعريف كلّ
التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

from typing import Annotated

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.offline_first import OperationKind, record_operation_offline
from fastapi import APIRouter, Depends, HTTPException
from pydantic import WrapValidator

from api import farm_scope
from api.api_models import ObservationRequest
from api.execution_feedback import ExtensionRequest, extension_enabled, record_extension
from api.field_readiness import MeasurementRequest, record_measurement
from api.irrigation_observations import TaskIrrigationObservationRequest
from api.platform_runtime import (
    _OFFLINE_QUEUE,
    _db_unavailable,
    require_permission,
    tenant_connection,
)
from api.task_irrigation_observations import record_observation

router = APIRouter()


def _select_observation_contract(value, validate):
    # The extension journal is off by default. Until it is switched on, this route answers and
    # documents itself exactly as if the journal did not exist.
    if isinstance(value, dict) and "extension" in value and extension_enabled():
        return ExtensionRequest.model_validate(value)
    # Never let an invalid irrigation envelope fall back to the legacy model,
    # whose compatibility behavior ignores unknown fields.
    if isinstance(value, dict) and "measurement" in value:
        return MeasurementRequest.model_validate(value)
    if isinstance(value, dict) and ("irrigation_observation" in value or "task_id" in value):
        return TaskIrrigationObservationRequest.model_validate(value)
    return validate(value)


ObservationInput = Annotated[
    ObservationRequest | TaskIrrigationObservationRequest | MeasurementRequest,
    WrapValidator(_select_observation_contract),
]


@router.post("/api/v1/observations")
async def observations(
    req: ObservationInput,
    user: UserSchema = Depends(require_permission(Permission.OBSERVATION_RECORD)),
):
    """تسجيل مشاهدة بالعقد القديم أو مظروف {task_id, irrigation_observation}.

    مظروف measurement لضبط المصدر وتقديم القياس ومراجعته داخل معاملة مستقلة.
    إفادة الري تُحفظ كحدث ملحق داخل معاملة، وتتطلب قاعدة متاحة؛ لا تعتمد الماء.
    العقد القديم يبقى في الطابور الذاكري مع إدامة best-effort في
    offline_pending_ops. تعذّر القاعدة لا يحوّل إفادة الري إلى الطابور القديم.
    """
    if isinstance(req, MeasurementRequest):
        try:
            async with tenant_connection(user) as conn:
                return await record_measurement(conn, user, req.measurement)
        except HTTPException:
            raise
        except Exception as exc:
            raise _db_unavailable("حفظ القياس الزراعي", exc) from exc

    if isinstance(req, TaskIrrigationObservationRequest):
        try:
            async with tenant_connection(user) as conn:
                return await record_observation(conn, user, req.task_id, req.irrigation_observation)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _db_unavailable("تسجيل ملاحظة الري", exc) from exc

    if isinstance(req, ExtensionRequest):
        return await record_extension(user, req)

    if req.tenant_id != user.tenant_id:
        raise HTTPException(status_code=403, detail="Tenant mismatch")
    try:
        await farm_scope.require_visible_fields(user, [req.field_id] if req.field_id else [])
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — لا تُسجَّل على حقل لم يُعرَف أهو من مزارعه
        raise _db_unavailable("تسجيل المشاهدة", exc) from exc

    op = record_operation_offline(
        _OFFLINE_QUEUE,
        tenant_id=req.tenant_id,
        user_id=user.user_id,
        kind=OperationKind.OBSERVATION_CREATE,
        payload=req.model_dump(),
    )
    from core.offline_first import SyncStatus

    from api.offline_pending_db import persist_pending_best_effort

    persisted = await persist_pending_best_effort(op, user)
    if op.status == SyncStatus.FAILED and not persisted:
        raise HTTPException(
            status_code=503,
            detail="طابور المزامنة المحلّيّ ممتلئ وتعذّر الحفظ الدائم — لم تُحفَظ المشاهدة",
        )
    return {
        "status": "recorded",
        "op_id": op.op_id,
        "queued_for_sync": True,
        "message_ar": "سُجّلت محلّياً، ستُحفظ عند الاتصال",
    }
