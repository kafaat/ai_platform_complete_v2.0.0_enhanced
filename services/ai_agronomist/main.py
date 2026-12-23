from __future__ import annotations

import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from shared.ai.rag_readiness import rag_operational_ready
from shared.security.gateway_deps import require_authenticated_user, require_trusted_tenant
from shared.tracing import configure_tracing

from . import ai_generation, approval, scouting_drafts
from .advisor_request import (
    AdvisorQuery,
    AdvisorReplayKey,
    OwnerWriteGate,
    owner_writes,
    run_advisor_request,
)
from .agent_stores import build_advisor_request_store, build_approval_store, build_audit_store
from .ai_evidence_runtime import (
    FIELD_ID_PATTERN,  # noqa: F401 — compatibility export for callers of main
    _ai_context_memory_lines,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _build_agent_tool_fetcher,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _confidence_from_payloads,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _evidence_sources,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _extract_ai_context_pack,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _extract_evidence_ids,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _fetch_canonical_field_state,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _field_memory_evidence_ids,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _generation_allowed,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _grounding_context_text,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _record_ai_advice_event,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _source_count,  # noqa: F401 — إعادة تصدير (نمط main.X للراوترات/الحُرّاس)
    _utc_timestamp,
)
from .ai_evidence_runtime import (
    build_evidence_response as _build_evidence_response_runtime,
)
from .approval_authz import (
    STATUS_RESUMED,
    approval_for_decision,
    commit_decision,
    read_approval,
    refuse_self_approval,
    require_approver_role,
    stamp_requester,
    visible_pending,
)
from .approval_authz import approved_resume_envelope as _approved_resume_envelope

logger = logging.getLogger("ai_agronomist.main")

VERSION = "2026.2-e2e-runtime"
RAG_BASE_URL = os.getenv("RAG_BASE_URL", "http://sahool-rag-retrieval:8000")
KNOWLEDGE_GRAPH_URL = os.getenv("KNOWLEDGE_GRAPH_URL", "http://sahool-knowledge-graph:8000")
GUARDRAILS_URL = os.getenv("GUARDRAILS_URL", "http://sahool-guardrails-engine:8000")


# جدولُ إعادة فحص التوليد بعد فشل الإقلاع. يُقرَأ ويُتحقَّق منه في `ai_generation`
# (منتهٍ · غيرُ سالب · وإلّا الافتراض) كي لا يُعيد `inf` الإيصالَ العالقَ نفسَه.
_GENERATION_RETRY_DELAYS: tuple[float, ...] = ai_generation.parse_preload_retry_delays(
    os.getenv("AI_GENERATION_PRELOAD_RETRY_DELAYS")
)


@asynccontextmanager
async def lifespan(app):
    async def preload():
        """يفحص التوليدَ عند الإقلاع، **ويُعيد المحاولة** إن فشل.

        **العطلُ الذي وُجِد هذا لأجله** (تدقيق v25، 2026-09-24): كان الفحصُ يجري
        **مرّةً واحدةً** عند الإقلاع. وإقلاعُ الخدمة يسابق إقلاعَ Ollama، فيقع
        `ConnectError` فيُخزَّن `{"status": "failed"}` ويبقى كذلك **إلى الأبد** —
        فيُبلِّغ `/readyz` عن فشلِ توليدٍ بينما نداءاتُ النموذج الحيّةُ تنجح.

        الحلقةُ نفسُها في `ai_generation.preload_with_retry` — مُستخرَجةٌ ومحقونةُ
        التبعيّات كي يُختبَر **ما تُشغّله الخدمة** لا نسخةٌ منه.

        **حدُّ صدقٍ مُعلَن:** هذا يُصلِح إيصالاً **عالقاً على فشلٍ قديم**. ولا يجعل
        الإيصالَ مراقبةً مستمرّة: نجاحٌ مُسجَّلٌ يبقى مُسجَّلاً وإن سقط النموذجُ بعده.
        """

        def record(receipt: dict) -> None:
            app.state.generation_startup = receipt

        await ai_generation.preload_with_retry(
            ai_generation.preload_local_generation,
            delays=_GENERATION_RETRY_DELAYS,
            sleep=asyncio.sleep,
            on_receipt=record,
        )

    app.state.generation_startup = {"status": "pending"}
    task = asyncio.create_task(preload())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="SAHOOL AI Agronomist Runtime", version=VERSION, lifespan=lifespan)
configure_tracing(app, "sahool-ai-agronomist")

# V58.2 — swappable, persistent-ready approval/audit stores (memory default; Redis via
# SAHOOL_AGENT_STORE_BACKEND=redis, fail-safe to memory). Replaces the v61.5 in-process
# ledgers so chat approvals/audits survive restarts + are multi-worker safe in production.
_AUDIT_STORE = build_audit_store()
_APPROVAL_STORE = build_approval_store()
_ADVISOR_REQUEST_STORE = build_advisor_request_store()


def _save_agent_tool_audit(record: dict[str, Any]) -> None:
    _AUDIT_STORE.append(record)


app.state.scouting_draft_approvals = scouting_drafts.ScoutingDraftApprovalState(
    lambda: _APPROVAL_STORE, _utc_timestamp, lambda record: _save_agent_tool_audit(record)
)
app.include_router(scouting_drafts.router)


def _save_pending_approval(request: dict[str, Any]) -> None:
    """Create-once: raises if the id exists or the store fails (tool_loop reports it as failed)."""
    _APPROVAL_STORE.create(request)


def _commit_decision(decided: dict[str, Any], *, tenant: str) -> None:
    commit_decision(_APPROVAL_STORE, decided, tenant=tenant)


def _approval_for_decision(incoming: dict[str, Any], *, tenant: str) -> dict[str, Any]:
    return approval_for_decision(_APPROVAL_STORE, incoming, tenant=tenant)


async def _retried_decision(
    base: dict[str, Any], status: str, user_id: str
) -> dict[str, Any] | None:
    """The stored decision when its own approver repeats it (its audit write may have failed)."""
    if base.get("status") != status or str(base.get("decided_by") or "") != user_id:
        return None
    return await asyncio.to_thread(read_approval, _APPROVAL_STORE, str(base.get("id") or ""))


async def _audit_decision(approval_id: Any, record: dict[str, Any]) -> None:
    """Audit a decision that is already committed.

    A failure cannot undo it, so the answer says what happened (503
    ``approval_decided_audit_unavailable``) and the same approver's retry writes the audit
    and gets the decision back. Anyone else still gets 409.
    """
    try:
        await asyncio.to_thread(_save_agent_tool_audit, record)
    except Exception as exc:  # noqa: BLE001 — any store failure leaves the audit unconfirmed
        logger.error(
            "approval %s is decided (%s) but its audit record was not written: %s",
            approval_id,
            record["outcome"],
            type(exc).__name__,
        )
        raise HTTPException(503, "approval_decided_audit_unavailable") from exc


class ApprovalDecisionRequest(BaseModel):
    approval: dict[str, Any]
    approver: str = Field(default="human", max_length=120)
    reason: str | None = Field(default=None, max_length=500)


async def _get_json(client: httpx.AsyncClient, url: str) -> tuple[bool, dict[str, Any]]:
    try:
        resp = await client.get(url, timeout=3.0)
        body = resp.json()
    except (httpx.HTTPError, ValueError):
        return False, {}
    if resp.status_code != 200 or not isinstance(body, dict):
        return False, {}
    return body.get("status") == "ready" and body.get("ready", True) is True, body


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "ai-agronomist",
        "version": VERSION,
        "request_replay_supported": _ADVISOR_REQUEST_STORE is not None,
    }


@app.get("/healthz/ai-provider")
async def ai_provider_snapshot() -> dict[str, Any]:
    """لقطة مزوّد الذكاء الرصديّة (بلا أسرار) — يستهلكها الرصد/الواجهة كمصدر حالة
    واحد (راية التوليد، المزوّد وصنفه، توافره، الكتالوج، أوضاع مشاركة البيانات).
    يُغلِق توصية تدقيق V51 (Provider Snapshot)."""
    return {
        **ai_generation.public_provider_snapshot(),
        "runtime_observation": await ai_generation.observe_provider_inventory(),
    }


@app.get("/v1/approvals/pending")
async def list_pending_approvals(
    request: Request,
    tenant: str = Depends(require_trusted_tenant),
    user_id: str = Depends(require_authenticated_user),
    x_user_role: str | None = Header(default=None, alias="X-User-Role"),
) -> dict[str, Any]:
    """يسرد الموافقات المعلّقة التي تسمح بها هويّة المستأجِر ودور المستخدم."""
    try:
        records = await asyncio.to_thread(_APPROVAL_STORE.list_pending)
    except Exception as exc:  # noqa: BLE001 — any partial or failed queue read is unavailable
        raise HTTPException(503, "approval_store_unavailable") from exc
    tenant_pending = [rec for rec in records if str(rec.get("tenant_id") or "") == str(tenant)]
    # Approver roles see the tenant's queue; everyone else only what it requested (hybrid).
    pending = visible_pending(tenant_pending, user_id, x_user_role)
    pending = await scouting_drafts.public_pending(
        _APPROVAL_STORE, pending, request, tenant, user_id, x_user_role or ""
    )
    return {"pending": pending, "count": len(pending)}


@app.post("/v1/approvals/approve")
async def approve_tool_request(
    req: ApprovalDecisionRequest,
    request: Request,
    tenant: str = Depends(require_trusted_tenant),
    user_id: str = Depends(require_authenticated_user),
    _role: str = Depends(require_approver_role),
) -> dict[str, Any]:
    """Normalize a human approval decision for a pending agent tool request.

    This endpoint does not execute the underlying mutating tool; execution must be handled
    by the owning domain service after authorization. It only records/returns the audited
    decision shape so the web UI can show a real approve/deny workflow without granting
    the model direct write access.

    SEC-3.1: the approver of record is the gateway-authenticated user id (``X-User-Id``),
    NOT the JSON body — a caller cannot spoof who approved by editing the payload.
    """
    base = await asyncio.to_thread(_approval_for_decision, req.approval, tenant=tenant)
    draft = await scouting_drafts.authorize_review(
        _APPROVAL_STORE, base, request, tenant, user_id, _role
    )
    refuse_self_approval(base, user_id)
    decided = await _retried_decision(base, approval.STATUS_APPROVED, user_id)
    replayed = decided is not None
    if decided is None:
        try:
            decided = approval.approve(
                base,
                approver=user_id,
                decided_at=_utc_timestamp(),
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        await asyncio.to_thread(_commit_decision, decided, tenant=tenant)
    envelope = _approved_resume_envelope(decided, draft)
    await _audit_decision(
        decided.get("id"),
        {
            "tool": decided.get("tool"),
            "params": decided.get("params") if isinstance(decided.get("params"), dict) else {},
            "tenant_id": decided.get("tenant_id"),
            "actor": decided.get("actor"),
            "user_id": user_id,  # T11 — من هويّة البوّابة لا من الجسم
            "outcome": "approved",
            "risk": decided.get("risk"),
            "capability": decided.get("capability"),
            "timestamp": decided.get("decided_at"),
            "field_id": envelope["field_id"],
            "input_hash": decided.get("input_hash"),
            "result_summary": "scouting_draft_approved_pending_resume"
            if draft is not None
            else "human_approved_pending_domain_execution",
            "result": envelope,
        },
    )
    return {
        "status": "approved",
        "approval": scouting_drafts.public_approval(decided, draft),
        "executes_tool": False,
        "resume": envelope,
        **({"replayed": True} if replayed else {}),
    }


@app.post("/v1/approvals/deny")
async def deny_tool_request(
    req: ApprovalDecisionRequest,
    request: Request,
    tenant: str = Depends(require_trusted_tenant),
    user_id: str = Depends(require_authenticated_user),
    _role: str = Depends(require_approver_role),
) -> dict[str, Any]:
    """Normalize a human denial decision for a pending agent tool request.

    SEC-3.1: the denier of record is the gateway-authenticated user id, not the body.
    """
    base = await asyncio.to_thread(_approval_for_decision, req.approval, tenant=tenant)
    draft = await scouting_drafts.authorize_review(
        _APPROVAL_STORE, base, request, tenant, user_id, _role
    )
    decided = await _retried_decision(base, approval.STATUS_DENIED, user_id)
    replayed = decided is not None
    if decided is None:
        try:
            decided = approval.deny(
                base,
                approver=user_id,
                decided_at=_utc_timestamp(),
                reason=req.reason or "denied_by_user",
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        await asyncio.to_thread(_commit_decision, decided, tenant=tenant)
    reason = decided.get("deny_reason")  # a retry repeats the recorded reason, not a new one
    await _audit_decision(
        decided.get("id"),
        {
            "tool": decided.get("tool"),
            "params": decided.get("params") if isinstance(decided.get("params"), dict) else {},
            "tenant_id": decided.get("tenant_id"),
            "actor": decided.get("actor"),
            "user_id": user_id,  # T11 — من هويّة البوّابة لا من الجسم
            "outcome": "denied",
            "risk": decided.get("risk"),
            "capability": decided.get("capability"),
            "timestamp": decided.get("decided_at"),
            "field_id": (decided.get("params") or {}).get("field_id")
            if isinstance(decided.get("params"), dict)
            else None,
            "input_hash": decided.get("input_hash"),
            "result_summary": reason,
            "result": {"reason": reason}
            if draft is None
            else {"reason": reason, "approval_id": draft.approval_id},
        },
    )
    return {
        "status": "denied",
        "approval": scouting_drafts.public_approval(decided, draft),
        "executes_tool": False,
        **({"replayed": True} if replayed else {}),
    }


class ApprovalResumeRequest(BaseModel):
    approval_id: str = Field(min_length=1, max_length=200)


@app.post("/v1/approvals/resume")
async def resume_approved_tool(
    req: ApprovalResumeRequest,
    request: Request,
    tenant: str = Depends(require_trusted_tenant),
    user_id: str = Depends(require_authenticated_user),
    _role: str = Depends(require_approver_role),
) -> dict[str, Any]:
    """V58.2 — resume a human-APPROVED agent tool as a governed execution handoff.

    Reads the STORED approval by id (a client cannot fabricate one), verifies it was
    approved, and returns the execution envelope for the owning domain service to run —
    this runtime still never executes the mutating tool itself
    (``executes_in_chat_runtime=False``). Unknown/not-approved ids fail closed.
    """
    stored = await asyncio.to_thread(read_approval, _APPROVAL_STORE, req.approval_id)
    # D01 — الاستئنافُ يخضع لملكيّة المستأجِر كالقرار سواءً بسواء: كان يقرأ بـ`id` وحدَه،
    # فيستأنف مستأجِرٌ مظروفَ موافقةٍ لغيره. والغائبُ وغيرُ المملوك جوابُهما واحد.
    if stored is None or str(stored.get("tenant_id") or "") != str(tenant):
        raise HTTPException(404, "approval_not_found")
    draft = await scouting_drafts.authorize_review(
        _APPROVAL_STORE, stored, request, tenant, user_id, _role
    )
    status = str(stored.get("status") or "")
    if (
        draft is not None
        and status in {approval.STATUS_APPROVED, STATUS_RESUMED}
        and stored.get("decided_by") != user_id
    ):
        raise HTTPException(403, "scouting_draft_reviewer_mismatch")
    if status == STATUS_RESUMED and str(stored.get("resumed_by") or "") == user_id:
        # The same approver retrying (e.g. the audit write failed after the transition) gets the
        # same handoff back, never a second authorization: the envelope names the approval id
        # and input hash the domain service deduplicates on. Anyone else gets 409 below.
        envelope = _approved_resume_envelope(stored, draft)
        return {
            "status": "resumed",
            "approval_id": req.approval_id,
            "resume": envelope,
            "replayed": True,
        }
    if status != approval.STATUS_APPROVED:
        raise HTTPException(409, f"approval_not_in_approved_state:{stored.get('status')}")
    # Single use: approved -> resumed in the store; a second resume loses the transition.
    resumed = {
        **stored,
        "status": STATUS_RESUMED,
        "resumed_by": user_id,
        "resumed_at": _utc_timestamp(),
    }
    try:
        won = await asyncio.to_thread(
            _APPROVAL_STORE.transition, req.approval_id, tenant, approval.STATUS_APPROVED, resumed
        )
    except Exception as exc:  # noqa: BLE001 — store error: the handoff is not known to be unique
        raise HTTPException(503, "approval_store_unavailable") from exc
    if not won:
        raise HTTPException(409, "approval_already_resumed")
    envelope = _approved_resume_envelope(resumed, draft)
    await asyncio.to_thread(
        _save_agent_tool_audit,
        {
            "tool": stored.get("tool"),
            "params": stored.get("params") if isinstance(stored.get("params"), dict) else {},
            "tenant_id": stored.get("tenant_id"),
            "user_id": user_id,  # T11 — المُستأنِف المُوثَّق، لا حقلٌ محفوظ قابلٌ للحقن
            "session_id": stored.get("session_id"),
            "actor": stored.get("actor"),
            "outcome": "resumed_for_scouting_draft"
            if draft is not None
            else "resumed_for_domain_execution",
            "risk": stored.get("risk"),
            "capability": stored.get("capability"),
            "input_hash": stored.get("input_hash"),
            "timestamp": _utc_timestamp(),
            "result_summary": "scouting_draft_pending_owner_persistence"
            if draft is not None
            else "handoff_to_domain_service",
            "result": envelope,
        },
    )
    return {"status": "resumed", "approval_id": req.approval_id, "resume": envelope}


class ExportPreviewRequest(BaseModel):
    prescription: dict[str, Any]
    format: str = Field(default="geojson", max_length=32)


@app.post("/v1/prescription/export-preview")
async def prescription_export_preview(req: ExportPreviewRequest) -> dict[str, Any]:
    """V62.2 — build a machine-format export PREVIEW for a VRA prescription.

    Preview only: the returned payload is ``machine_executable=False`` /
    ``requires_approval=True``. Writing to a controller / exporting a real file stays
    the ``create_prescription_map`` high-risk approval + agronomist review — this
    endpoint never performs it.
    """
    from .prescription_export_adapters import build_prescription_export

    result = build_prescription_export(req.prescription, req.format)
    result.setdefault("executes_export", False)
    return result


@app.get("/metrics")
async def metrics() -> Response:
    # Minimal Prometheus-compatible surface for runtime smoke checks.
    # Detailed per-request counters belong in the gateway/OTEL layer; this keeps
    # the service observable even in lightweight compose deployments.
    body = "\n".join(
        [
            "# HELP sahool_ai_agronomist_info Static service info",
            "# TYPE sahool_ai_agronomist_info gauge",
            f'sahool_ai_agronomist_info{{version="{VERSION}"}} 1',
            "# HELP sahool_ai_agronomist_evidence_only Evidence-only safety invariant",
            "# TYPE sahool_ai_agronomist_evidence_only gauge",
            "sahool_ai_agronomist_evidence_only 1",
            "",
        ]
    )
    return Response(content=body, media_type="text/plain; version=0.0.4")


def _rag_observation(rag: dict[str, Any], *, owner_ready: bool, ready: bool) -> dict[str, Any]:
    """Expose the RAG owner's revalidation measurement without forwarding its response body."""
    profile = rag.get("embedding_space_identity")
    index = rag.get("profile_index_revalidation")
    profile = profile if isinstance(profile, dict) else {}
    index = index if isinstance(index, dict) else {}
    identity = {}
    identifier = r"[a-zA-Z0-9_.-]{1,128}"
    identity_patterns = {
        "basis": r"profile_bound|dimension_only",
        "retrieval_profile": identifier,
        "reindex_revision": identifier,
        "embedding_model_digest": r"(?:sha256:)?[0-9a-f]{64}",
    }
    for field, pattern in identity_patterns.items():
        value = profile.get(field)
        if isinstance(value, str) and re.fullmatch(pattern, value):
            identity[field] = value
    age, interval = index.get("age_seconds"), index.get("refresh_interval_seconds")
    age_valid = type(age) in (int, float) and 0 <= age < float("inf")
    interval_valid = type(interval) in (int, float) and 0 < interval < float("inf")
    measured = age_valid and interval_valid
    observation: dict[str, Any] = {"embedding_space_identity": identity}
    if measured:
        measurement = {"age_seconds": age, "refresh_interval_seconds": interval}
        observation["profile_index_revalidation"] = measurement
    if not owner_ready:
        reason = "owner_unavailable"
    elif not ready or identity.keys() != identity_patterns.keys():
        reason = "operational_proof_missing"
    elif not measured:
        reason = "profile_revalidation_unverified"
    else:
        reason = "profile_revalidation_stale" if age >= interval else None
    status = "ready" if ready else "not_ready"
    return {"status": status, **observation, "reason": reason}


async def _replay_aof_ready() -> bool | None:
    store = _ADVISOR_REQUEST_STORE
    return None if store is None else await asyncio.to_thread(store.aof_available)


@app.get("/readyz")
async def readyz() -> dict[str, Any]:
    async with httpx.AsyncClient() as client:
        (rag_owner_ok, rag), (kg_ok, _), (guard_ok, _), replay_aof_ok = await asyncio.gather(
            _get_json(client, f"{RAG_BASE_URL.rstrip('/')}/readyz"),
            _get_json(client, f"{KNOWLEDGE_GRAPH_URL.rstrip('/')}/readyz"),
            _get_json(client, f"{GUARDRAILS_URL.rstrip('/')}/readyz"),
            _replay_aof_ready(),
        )
    # Operational readiness is measured separately from authority cutover.
    rag_ok = rag_owner_ok and rag_operational_ready(rag)
    deps = {"rag": rag_ok, "knowledge_graph": kg_ok, "guardrails": guard_ok}
    if replay_aof_ok is not None:
        deps["request_replay_aof"] = replay_aof_ok
    details = {name: {"status": "ready" if ok else "unavailable"} for name, ok in deps.items()}
    details["rag"] = _rag_observation(rag, owner_ready=rag_owner_ok, ready=rag_ok)
    if replay_aof_ok is False:
        details["request_replay_aof"]["reason"] = "aof_unconfirmed"
    body = {"service": "ai-agronomist", "dependencies": deps, "details": details}
    if not all(deps.values()):
        raise HTTPException(503, {"status": "not_ready", **body})
    startup = getattr(app.state, "generation_startup", {"status": "not_started"})
    return {"status": "ready", **body, "generation_startup": startup}


async def _build_evidence_response(
    req: AdvisorQuery,
    *,
    endpoint_mode: str,
    x_tenant_id: str | None,
    x_agent_token: str | None = None,
    x_user_id: str | None = None,
    authorization: str | None = None,
    replay_keys: list[str] | None = None,
) -> dict[str, Any]:
    # Delegate the user credential only to the Platform owner for field access.
    actor_headers: dict[str, str] = {}
    if req.field_id and authorization is not None:
        actor_headers["Authorization"] = authorization
        if x_user_id:
            actor_headers["X-User-Id"] = x_user_id

    async def run_advisor(before_owner_write: OwnerWriteGate | None = None) -> dict[str, Any]:
        return await _build_evidence_response_runtime(
            req,
            endpoint_mode=endpoint_mode,
            x_tenant_id=x_tenant_id,
            x_agent_token=x_agent_token,
            actor_headers=actor_headers,
            **owner_writes(
                before_owner_write,
                save_agent_tool_audit=_save_agent_tool_audit,
                save_pending_approval=stamp_requester(_save_pending_approval, x_user_id),
            ),
        )

    return await run_advisor_request(
        req,
        endpoint_mode=endpoint_mode,
        x_tenant_id=x_tenant_id,
        x_agent_token=x_agent_token,
        gateway_user_id=x_user_id,
        actor_headers=actor_headers,
        replay_keys=replay_keys,
        store=_ADVISOR_REQUEST_STORE,
        run_advisor=run_advisor,
    )


@app.post("/v1/query")
async def query(
    req: AdvisorQuery,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    authorization: Annotated[str | None, Header()] = None,
    replay_keys: AdvisorReplayKey = None,
) -> dict[str, Any]:
    return await _build_evidence_response(
        req,
        endpoint_mode="query",
        x_tenant_id=x_tenant_id,
        x_agent_token=x_agent_token,
        x_user_id=x_user_id,
        authorization=authorization,
        replay_keys=replay_keys,
    )


@app.post("/v1/chat")
async def chat(
    req: AdvisorQuery,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    authorization: Annotated[str | None, Header()] = None,
    replay_keys: AdvisorReplayKey = None,
) -> dict[str, Any]:
    return await _build_evidence_response(
        req,
        endpoint_mode="chat",
        x_tenant_id=x_tenant_id,
        x_agent_token=x_agent_token,
        x_user_id=x_user_id,
        authorization=authorization,
        replay_keys=replay_keys,
    )


@app.post("/v1/explain")
async def explain(
    req: AdvisorQuery,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    authorization: Annotated[str | None, Header()] = None,
    replay_keys: AdvisorReplayKey = None,
) -> dict[str, Any]:
    return await _build_evidence_response(
        req,
        endpoint_mode="explain",
        x_tenant_id=x_tenant_id,
        x_agent_token=x_agent_token,
        x_user_id=x_user_id,
        authorization=authorization,
        replay_keys=replay_keys,
    )


@app.post("/v1/recommend")
async def recommend(
    req: AdvisorQuery,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
    authorization: Annotated[str | None, Header()] = None,
    replay_keys: AdvisorReplayKey = None,
) -> dict[str, Any]:
    # Kept for UI compatibility only. It intentionally returns evidence-only output and never prescriptions/tasks.
    return await _build_evidence_response(
        req,
        endpoint_mode="recommend_evidence_only",
        x_tenant_id=x_tenant_id,
        x_agent_token=x_agent_token,
        x_user_id=x_user_id,
        authorization=authorization,
        replay_keys=replay_keys,
    )
