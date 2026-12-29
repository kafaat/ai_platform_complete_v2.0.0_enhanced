"""api/routers/pest_escalation.py — تصعيد الآفة (Pest Escalation Workflow)
=====================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدالّة حرفيّاً مع تغيير ``@app`` إلى ``@router``.

النموذج ``PestEscalationRequest`` والمساعِد ``_get_workflow_store`` (مع مفرده
``_INMEM_WORKFLOW_STORES``) يبقيان مُعرَّفَين في ``api.main`` ويُستورَد المساعِد من
هنا (حفظاً لـ_rebuild_pydantic_models — لا تُنقَل النماذج/المساعِدات). الاستيرادات
الكسولة داخل الدالّة تبقى كما هي. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد
هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

import logging

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.api_models import PestEscalationRequest, refuse_unbound_advice
from api.platform_runtime import _get_workflow_store, require_permission, tenant_connection

router = APIRouter()
logger = logging.getLogger(__name__)


async def _without_citations(req: PestEscalationRequest) -> PestEscalationRequest:
    """The rejection as it is recorded: what it rejects, without the fields that cite advice.

    The recorded context outlives the rejection, and a later approval of the same workflow would
    carry a citation on. What is rejected is still named by the id in the request itself.
    """
    cited = {}
    for name, value in req:
        try:
            await refuse_unbound_advice({name: value})
        except HTTPException:
            cited[name] = None
    return req.model_copy(update=cited)


@router.post("/api/v1/pest-escalation/run")
async def pest_escalation_run(
    req: PestEscalationRequest,
    user: UserSchema = Depends(require_permission(Permission.PESTICIDE_APPROVE)),
):
    """يشغّل/يستأنف تدفّق تصعيد الآفة (durable + HIL).

    أوّل نداء (بـpest_type/severity): يصل لخطوة الموافقة ثمّ يُعلَّق (suspended).
    نداء ثانٍ بنفس workflow_id + approval_status=approved: يُستأنف فينفّذ ثمّ يُتابع.
    سيادة: tenant_id من التوكن (لا من الجسم). HIL: لا تنفيذ قبل موافقة الخبير."""
    kept = req
    try:
        await refuse_unbound_advice(req)
    except HTTPException:
        if req.approval_status != "rejected":
            raise
        kept = await _without_citations(req)  # a rejection is never refused
    import asyncio as _aio

    from core.chemical_lineage import ChemicalBoundary, audit_chemical_lineage
    from core.correlation import set_correlation
    from core.pest_escalation_flow import (
        evaluate_pesticide_guardrails,
        run_pest_escalation,
        summarize_pest_execution,
    )
    from core.workflow_engine import WorkflowInputConflict, WorkflowLeasedError, workflow_trace

    set_correlation()  # خيط تتبّع موحّد لكلّ ما ينتج عن هذا الطلب
    lineage = audit_chemical_lineage(
        field_id=req.field_id,
        season_id=req.season_id,
        diagnosis_ref=req.diagnosis_ref,
        evidence_ref=req.evidence_ref,
        # Increment 2: tenant from the authenticated context (never the body) so the
        # hardened audit can check TENANT_MISMATCH against the diagnosis owner.
        tenant_id=str(user.tenant_id),
        boundary=(
            ChemicalBoundary.EXECUTE
            if req.approval_status == "approved"
            else ChemicalBoundary.DRAFT
        ),
        human_approval=req.approval_status == "approved",
    )
    if not lineage.compliant:
        logger.warning(
            "fii chemical lineage violation tenant_id=%s workflow_id=%s violations=%s mode=%s",
            user.tenant_id,
            req.workflow_id,
            ",".join(lineage.violations),
            lineage.mode,
        )
        if lineage.mode == "enforce":
            raise HTTPException(
                status_code=422, detail={"code": "CHEMICAL_LINEAGE_REQUIRED", **lineage.to_dict()}
            )
    initial: dict = {"chemical_lineage_audit": lineage.to_dict()}
    if kept.season_id:
        initial["season_id"] = kept.season_id
    if kept.diagnosis_ref:
        initial["diagnosis_ref"] = kept.diagnosis_ref
    if kept.evidence_ref:
        initial["evidence_ref"] = kept.evidence_ref
    if kept.pest_type is not None:
        initial["pest_type"] = kept.pest_type
    if kept.severity:
        initial["severity"] = kept.severity
    if kept.field_id:
        initial["field_id"] = kept.field_id
    if kept.approval_status:
        initial["approval_status"] = kept.approval_status

    # W0-01: بوّابة السلامة الكيميائيّة من الخادم (لا من المتصفّح). خطوة التنفيذ لا ترشّ
    # إلّا إذا أعاد guardrails-engine allowed is True؛ الرفض/401/422/المهلة/الخطأ حجب.
    # الهويّة والمستأجِر من التوكن المُتحقَّق، والأدلّة من سياق الخادم لا من الجسم.
    tenant_id = str(user.tenant_id)
    user_id = user.user_id
    loop = _aio.get_running_loop()

    def _safety_gate(ctx: dict) -> dict:
        # W1-12: farm economics, area and seasonal water from the tenant's recorded ledger
        # (server-side, with provenance). No database ⇒ no facts ⇒ evidence_unavailable.
        from core.farm_operations_ledger import threadsafe_farm_context_fn

        from api import platform_runtime

        sink: dict = {}
        farm_fn = None
        if platform_runtime._DB_POOL is not None:
            farm_fn = threadsafe_farm_context_fn(
                loop,
                lambda: tenant_connection(user),
                tenant_id,
                ctx.get("season_id"),
                sink=sink,
            )
        verdict = evaluate_pesticide_guardrails(
            ctx, tenant_id=tenant_id, user_id=user_id, farm_context_fn=farm_fn
        )
        if "farm_context" in sink:  # what the gate saw, kept in the workflow state
            verdict = {**verdict, "farm_context": sink["farm_context"]}
        return verdict

    store = _get_workflow_store(str(user.tenant_id))  # سياق RLS للقراءة/الاستئناف
    # المخزن المعمّر متزامن (asyncio.run داخليّاً) ⇒ نُشغّله في thread لا في الحلقة
    try:
        state = await _aio.to_thread(
            run_pest_escalation,
            req.workflow_id,
            store=store,
            tenant_id=str(user.tenant_id),
            initial_context=initial or None,
            safety_gate_fn=_safety_gate,
        )
    except WorkflowInputConflict as exc:
        raise HTTPException(status_code=409, detail="workflow_input_conflict") from exc
    except WorkflowLeasedError as exc:
        raise HTTPException(status_code=409, detail="workflow_in_progress") from exc
    execute_result = state.step_results.get("execute") or {}
    if execute_result.get("blocked_by") == "guardrails":
        logger.warning(
            "pest escalation execute blocked by guardrails tenant_id=%s workflow_id=%s status=%s",
            user.tenant_id,
            req.workflow_id,
            (execute_result.get("guardrails") or {}).get("status"),
        )
    return {
        "workflow": workflow_trace(state),
        # Physical execution is not inferred from workflow.status == "completed".
        "execution": summarize_pest_execution(state),
        "context": state.context,
        "step_results": state.step_results,
    }
