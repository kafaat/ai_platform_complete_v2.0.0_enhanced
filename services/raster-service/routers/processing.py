"""routers/processing.py — معالجة المؤشّرات غير المتزامنة (Process / Batch)
======================================================================
شريحة من تفكيك ``main.py`` إلى وحدات ``APIRouter`` (سلوك محفوظ).

نُقلت المُعالِجات حرفيّاً مع تغيير ``@app`` إلى ``@router``؛ المسارات/المنطق مطابقة.
التبعيّات المشتركة تُستورد من الوحدات المفككة مباشرة؛ يمنع الحارس رجوع الراوترات إلى ``main``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

import indicator_batch_claim
import raster_api_models as api_models
import raster_batch_job_store
import raster_batch_observability
import raster_batch_runtime_leases
import raster_processing_runtime
import raster_runtime_state
import raster_security_context
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from pydantic import ValidationError

router = APIRouter()
logger = logging.getLogger("raster-service")


@router.post("/v1/process")
async def process_raster(
    req: api_models.ProcessRequest,
    background_tasks: BackgroundTasks,
    x_agent_token: str = Header(None),
):
    raster_security_context.require_service_token(x_agent_token)
    """يبدأ معالجة مؤشّر (خلفيّة — لا يحجب الطلب، مهمّ تحت الحمل). يُرجع job_id للاستعلام."""
    # P3-AUTH: مالك المهمّة (رأس≠جسم ⇒ 403) يُحسَم قبل أيّ كتابة.
    owner = raster_security_context.job_owner_tenant(req.tenant_id)
    if not req.raster_url:
        raise HTTPException(400, "raster_url مطلوب (ارفع الراستر أوّلاً).")
    req = await raster_processing_runtime.bind_clip_to_stored_field(req)
    job_id = f"job_{uuid.uuid4().hex[:12]}"
    j = {
        "job_id": job_id,
        # P3-AUTH: المهمّة تُربط بمستأجِرها فتُفرَض الملكيّة على قراءة الحالة/النتيجة.
        "tenant_id": owner,
        "status": api_models.JobStatus.pending,
        "progress_pct": 0,
        "created_at": datetime.now(UTC).isoformat(),
    }
    raster_runtime_state.JOBS.set(job_id, j)
    background_tasks.add_task(raster_processing_runtime.run_processing, job_id, req)
    return {
        "job_id": job_id,
        "status": j["status"],
        "progress_pct": j["progress_pct"],
        "created_at": j["created_at"],
        "started_at": j.get("started_at"),
        "finished_at": j.get("finished_at"),
        "error_message": j.get("error_message"),
    }


@router.post("/v1/raw/process")
async def process_raw_data(
    req: api_models.RawDataProcessRequest,
    x_agent_token: str = Header(None),
):
    """يفحص الراستر الخام ويعيد metadata + إحصاءات النطاقات بلا حساب مؤشرات.

    هذا مسار QA/provenance للبيانات الخام قبل أي NDVI/EVI/...؛ لا يصنع مؤشراً
    زراعياً ولا يحفظ نتيجة كأنها طبقة مؤشر.
    """
    raster_security_context.require_service_token(x_agent_token)
    if not req.raster_url:
        raise HTTPException(400, "raster_url مطلوب لمعالجة البيانات الخام")
    try:
        return raster_processing_runtime.process_raw_raster(req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/v1/process/batch")
async def process_batch(
    req: api_models.BatchProcessRequest,
    background_tasks: BackgroundTasks,
    x_agent_token: str = Header(None),
):
    """معالجة دفعيّة: عدّة مؤشّرات من نفس المشهد في مهمّة واحدة (كفاءة I/O).

    بدل طلب لكلّ مؤشّر، طلب واحد يحسب NDVI+NDRE+NDSI+... من نفس المشهد. مفيد
    جدّاً للأتمتة (مشهد جديد → كلّ المؤشّرات دفعةً). خلفيّة، يُرجِع job_id.
    """
    raster_security_context.require_service_token(x_agent_token)
    if not req.raster_url:
        raise HTTPException(400, "raster_url مطلوب (ارفع الراستر أوّلاً).")
    if not req.indicators:
        raise HTTPException(400, "indicators مطلوبة (مؤشّر واحد على الأقلّ).")
    # P3-AUTH: قبل الحجز — مفتاح الدفعة يُبنى من tenant_id الجسم، فرأسٌ مخالف كان يحجز
    # مفتاح مستأجِر آخر لمهمّةٍ لا يقرؤها (404) حتّى انقضاء الحجز.
    owner = raster_security_context.job_owner_tenant(req.tenant_id)
    req = await raster_processing_runtime.bind_clip_to_stored_field(req)
    claim_key = indicator_batch_claim.batch_claim_key(req)
    proposed_job_id = f"batch_{claim_key[4:16]}"
    durable = await raster_batch_job_store.claim_or_recover(
        claim_key=claim_key,
        job_id=proposed_job_id,
        tenant_id=str(req.tenant_id),
        field_id=str(req.field_id) if req.field_id else None,
        req=req,
    )
    if durable.available:
        job_id = durable.job_id
        claim_acquired = durable.acquired
        claim_backend = "postgres"
        recovered = durable.recovered
        durable_status = durable.status
        lease_token = durable.lease_token
        durable_result = durable.result_payload
        durable_error = durable.error_code
    else:
        claim = indicator_batch_claim.BATCH_CLAIMS.claim(claim_key, proposed_job_id)
        job_id = claim.job_id
        claim_acquired = claim.acquired
        claim_backend = claim.backend
        recovered = False
        durable_status = "unavailable"
        lease_token = None
        durable_result = None
        durable_error = None
    if not claim_acquired:
        raster_batch_observability.inc("claims_deduplicated_total")
        existing = raster_runtime_state.JOBS.get(job_id) or {}
        response_status = existing.get("status") or durable_status or api_models.JobStatus.pending
        response = {
            "job_id": job_id,
            "status": response_status,
            "indicators": [i.value for i in req.indicators],
            "deduplicated": True,
            "claim_backend": claim_backend,
            "durable_status": durable_status,
            "note": "طلب مطابق قيد المعالجة أو مكتمل؛ أُعيد job_id السلطوي نفسه",
        }
        if durable_result is not None:
            response["result"] = durable_result
        if durable_error:
            response["error_code"] = durable_error
        return response
    if recovered and durable.request_payload:
        # The job keeps the id its first caller polls, so it runs that caller's request.
        try:
            req = api_models.BatchProcessRequest.model_validate(durable.request_payload)
        except ValidationError:
            # Stored by a version that took what this one refuses. This caller's request has the
            # same key and was accepted: a refusal here would leave the lease taken and no run.
            logger.warning("batch %s: the stored request is no longer valid", job_id)
    raster_batch_observability.inc("claims_acquired_total")
    raster_batch_runtime_leases.set_token(job_id, lease_token)
    raster_runtime_state.JOBS.set(
        job_id,
        {
            "job_id": job_id,
            "tenant_id": owner,
            "status": api_models.JobStatus.pending,
            "progress_pct": 0,
            "created_at": datetime.now(UTC).isoformat(),
            "indicators": [i.value for i in req.indicators],
            "batch_claim_key": claim_key,
            "claim_backend": claim_backend,
            "claim_recovered": recovered,
        },
    )
    background_tasks.add_task(raster_processing_runtime.run_batch_processing, job_id, req)
    return {
        "job_id": job_id,
        "status": api_models.JobStatus.pending,
        "indicators": [i.value for i in req.indicators],
        "deduplicated": False,
        "claim_backend": claim_backend,
        "claim_recovered": recovered,
        "note": "استعلم /v1/jobs/{job_id} — batch_results + batch_failed عند الاكتمال",
    }
