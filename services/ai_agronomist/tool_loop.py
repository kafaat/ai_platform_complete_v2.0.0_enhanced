"""حلقة استدعاء الأدوات المحوكَمة (V56 — الوصل الحيّ).

النموذج يُرجِع طلبات أدوات (tool_calls)؛ هذه الحلقة تُنفّذها **عبر بوّابة الحوكمة**
(المرحلة ٢): أدوات القراءة تُنفَّذ فوراً بجالب محقون؛ المُعدِّلة/العالية تُحوَّل إلى
طلبات موافقة بشريّة (لا تُنفَّذ)؛ كلّ استدعاء يُدوَّن. مُقيَّدة العدد (منع الإفراط).

دالّة صرفة قابلة للاختبار: الجالب (نداءات القراءة الحيّة) وحاقن التدقيق يُمرَّران —
لا خدمات ولا نموذج حيّ هنا. ``timestamp`` من الخارج (حتميّ). تُرجِع نتائج جاهزة
لـ``harness_transparency`` (المرحلة ٥).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from threading import Event
from typing import Any

from shared.ai.tool_audit import redact_params

from . import tool_governance
from .agent_stores import ApprovalWriteUnconfirmedError
from .approval import build_approval_request, emit_audit, input_hash
from .tool_executor import (
    OUTCOME_FAILED,
    OUTCOME_PENDING_APPROVAL,
    execute_read_tool,
    plan_tool_call,
)

logger = logging.getLogger("ai_agronomist.tool_loop")

ToolFetcher = Callable[[str, "dict[str, Any]"], Any]
AuditSaver = Callable[["dict[str, Any]"], None]
ApprovalSaver = Callable[["dict[str, Any]"], None]

MAX_TOOL_CALLS = 8  # سقف صارم لكلّ دفعة: يمنع حلقة أدوات لا تنتهي.
# V58.2c — سقف إجماليّ عبر كلّ جولات run واحد (لا لكلّ دفعة). مع max_tool_rounds=3
# وMAX_TOOL_CALLS=8 كان الحدّ النظريّ 24 أداة؛ هذا يقصّه إلى ميزانية تشغيل معقولة.
DEFAULT_RUN_TOOL_BUDGET = 12
OUTCOME_DUPLICATE_TOOL_CALL = "duplicate_tool_call"
OUTCOME_SKIPPED_PENDING_GATE = "skipped_pending_gate"
# V52 — tool blocked by the tenant AI policy envelope's ``allowed_tools`` allow-list.
OUTCOME_TOOL_BLOCKED_BY_POLICY = "tool_blocked_by_policy"
# The approval store refused or failed to persist the request: no approval exists to decide.
APPROVAL_NOT_PERSISTED = "approval_not_persisted"
APPROVAL_WRITE_UNCONFIRMED = "approval_write_unconfirmed"
TOOL_AUDIT_UNCONFIRMED = "tool_audit_unconfirmed"


async def run_tool_calls_in_thread(
    tool_calls: list[dict[str, Any]] | None, *, deadline: float, **options: Any
) -> dict[str, Any]:
    """Stop admitting tools at the deadline while allowing an in-flight call to settle."""
    remaining = deadline - asyncio.get_running_loop().time()
    cutoff = time.monotonic() + remaining
    cancelled = Event()

    def stop_requested() -> bool:
        return cancelled.is_set() or time.monotonic() >= cutoff

    try:
        return await asyncio.to_thread(
            run_tool_calls, tool_calls, stop_requested=stop_requested, **options
        )
    except asyncio.CancelledError:
        cancelled.set()
        raise


def run_tool_calls(
    tool_calls: list[dict[str, Any]] | None,
    *,
    allowed_capabilities: list[str] | None,
    fetcher: ToolFetcher | None,
    tenant_id: str,
    actor: str,
    timestamp: str,
    audit_saver: AuditSaver | None = None,
    approval_saver: ApprovalSaver | None = None,
    max_calls: int = MAX_TOOL_CALLS,
    provider: str | None = None,
    model: str | None = None,
    run_budget: int | None = None,
    run_spent: int = 0,
    dedupe_seen: set[str] | None = None,
    stop_on_pending: bool = False,
    allowed_tools: set[str] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """يُنفّذ طلبات أدوات النموذج عبر الحوكمة. كلّ عنصر: ``{tool, params?, id?}``.

    يُرجِع: ``{tool_calls, pending_approvals, truncated, handled_count, budget_exhausted}``
    — جاهزةً لإسقاط الشفافيّة. القراءة المسموحة تُنفَّذ؛ المُعدِّلة/العالية ⇒ طلب موافقة.

    V58.2c — حماية إساءة الحلقة (كلّها اختياريّة، الافتراضيّ يحفظ سلوك V56):
    - ``run_budget``/``run_spent``: سقف إجماليّ عبر جولات run (المتّصِل يجمع ``handled_count``).
    - ``dedupe_seen``: مجموعة يصونها المتّصِل؛ استدعاء بنفس ``tool+input_hash`` يُرفَض (لا يُنفَّذ).
    - ``stop_on_pending``: بعد أوّل طلب موافقة في الدفعة، تُتخطّى بقيّة الأدوات (لا تفرّع بعد البوّابة)."""

    # V52 — tenant AI policy envelope tool gate. ``allowed_tools=None`` ⇒ no envelope gate
    # (backward-compatible V56 behaviour). When a set is supplied by the caller (from the
    # platform-authored envelope), a tool outside it is rejected fail-closed with an explicit
    # ``tool_blocked_by_policy`` outcome — BEFORE arg validation, capability check, or approval.
    # This *composes* with capability/risk/approval governance; it never widens it.
    requests = [c for c in (tool_calls or []) if isinstance(c, dict)]
    truncated = len(requests) > max_calls
    requests = requests[:max_calls]

    results: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    handled = 0
    budget_exhausted = False
    gate_hit = False

    for idx, call in enumerate(requests):
        if stop_requested is not None and stop_requested():
            truncated = True
            break
        name = str(call.get("tool") or "")
        raw_params = call.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}
        # Shown beside the redacted arguments, so only what can be an identifier.
        field_id = params.get("field_id")
        field_id = field_id if isinstance(field_id, (str, int)) else None
        call_id = str(call.get("id") or f"req-{idx}")

        # V58.2c — run-level tool budget across rounds: stop before over-spending.
        if run_budget is not None and (run_spent + handled) >= run_budget:
            budget_exhausted = True
            truncated = True
            break

        # V58.2c — human-approval gate: after the first pending approval in this batch,
        # do not execute further tools — return an explicit skip so the model stops
        # fanning out and instead explains that execution awaits a human.
        if stop_on_pending and gate_hit:
            results.append(
                {
                    "tool_call_id": call_id,
                    "tool": name,
                    "outcome": OUTCOME_SKIPPED_PENDING_GATE,
                    "reason": "skipped_after_pending_approval",
                    "data": None,
                    "requires_approval": False,
                    "result_summary": "skipped:pending_approval_gate",
                }
            )
            handled += 1
            continue

        # V52 — envelope allow-list gate: a tool not permitted by the tenant policy envelope
        # is rejected without execution/approval (fail-closed, explicit outcome, audited).
        if allowed_tools is not None and name not in allowed_tools:
            result = {
                "tool_call_id": call_id,
                "tool": name,
                "outcome": OUTCOME_TOOL_BLOCKED_BY_POLICY,
                "reason": "tool_not_in_allowed_tools",
                "data": None,
                "requires_approval": False,
                "field_id": field_id,
                "result_summary": "blocked:tool_not_in_allowed_tools",
            }
            _record_audit(
                result, _audit_from_result(result, tenant_id, actor, timestamp), audit_saver
            )
            results.append(result)
            handled += 1
            continue

        # V58.2b — reject malformed/missing-required/bad-enum args BEFORE any execution
        # or approval request (explicit outcome, fail-closed — never run with silent {}).
        # SAFE-01 — arguments that are not one JSON object are refused first, with their own
        # reason; ``params`` is ``{}`` only when the call carried no ``params`` key at all.
        reason = tool_governance.malformed_arguments_reason(call)
        ok = reason is None
        if ok:
            ok, reason = tool_governance.validate_tool_args(name, params)
        if not ok:
            result = tool_governance.malformed_result(name, call_id, reason or "invalid_arguments")
            _record_audit(
                result, _audit_from_result(result, tenant_id, actor, timestamp), audit_saver
            )
            results.append(result)
            handled += 1
            continue

        # V58.2c — dedupe identical (tool, input_hash) calls across the whole run; a repeat
        # is rejected without execution (defends against a model looping on the same call).
        input_h = input_hash(params)
        dedupe_key = f"{name}:{input_h}"
        if dedupe_seen is not None and dedupe_key in dedupe_seen:
            result = {
                "tool_call_id": call_id,
                "tool": name,
                "outcome": OUTCOME_DUPLICATE_TOOL_CALL,
                "reason": "duplicate_input_hash",
                "data": None,
                "requires_approval": False,
                "input_hash": input_h,
                "params": redact_params(params),
                "field_id": field_id,
                "result_summary": "skipped:duplicate_tool_call",
            }
            _record_audit(
                result, _audit_from_result(result, tenant_id, actor, timestamp), audit_saver
            )
            results.append(result)
            handled += 1
            continue
        if dedupe_seen is not None:
            dedupe_seen.add(dedupe_key)

        plan = plan_tool_call(name, params, allowed_capabilities)
        if stop_requested is not None and stop_requested():
            truncated = True
            break
        if plan["outcome"] == OUTCOME_PENDING_APPROVAL:
            # فعل مُعدِّل/عالٍ: لا يُنفَّذ — يُنشأ طلب موافقة بشريّة (المرحلة ٤).
            req = build_approval_request(
                tool_call_id=call_id,
                tool_name=name,
                params=params,
                tenant_id=tenant_id,
                actor=actor,
                risk=plan["risk"],
                capability=plan["capability"],
                requested_at=timestamp,
            )
            failure_reason = None
            if approval_saver is not None:
                if stop_requested is not None and stop_requested():
                    truncated = True
                    break
                try:
                    approval_saver(req)
                except ApprovalWriteUnconfirmedError:
                    failure_reason = APPROVAL_WRITE_UNCONFIRMED
                    logger.warning("حفظ طلب الموافقة غير مؤكد %s", req["id"])
                except Exception as exc:  # noqa: BLE001 — any store failure ⇒ explicit failed result
                    # A pending approval that was not stored cannot be decided: advertising it
                    # would show the user an approve button for a record that does not exist.
                    failure_reason = APPROVAL_NOT_PERSISTED
                    logger.warning("فشل حفظ طلب الموافقة %s: %s", req["id"], type(exc).__name__)
            gate_hit = True  # V58.2c — halt further tool execution in this batch.
            if failure_reason is None:
                pending.append(req)
                result = {
                    "tool_call_id": call_id,
                    "tool": name,
                    "outcome": OUTCOME_PENDING_APPROVAL,
                    "reason": plan["reason"],
                    "risk": plan["risk"],
                    "capability": plan["capability"],
                    "requires_approval": plan["requires_approval"],
                    "data": None,
                    "approval_id": req["id"],
                    "params": redact_params(params),
                    "input_hash": req["input_hash"],
                    "field_id": field_id,
                    "result_summary": req["result_summary"],
                }
            else:
                result = {
                    "tool_call_id": call_id,
                    "tool": name,
                    "outcome": OUTCOME_FAILED,
                    "reason": failure_reason,
                    "risk": plan["risk"],
                    "capability": plan["capability"],
                    "requires_approval": plan["requires_approval"],
                    "data": None,
                    "params": redact_params(params),
                    "input_hash": req["input_hash"],
                    "field_id": field_id,
                    "result_summary": failure_reason,
                }
        else:
            # قراءة مسموحة (أو مرفوضة) — المنفّذ يحكم ويُدوّن؛ لا كتابة هنا.
            result = execute_read_tool(
                name,
                params,
                allowed_capabilities,
                fetcher,
                tenant_id=tenant_id,
                actor=actor,
                timestamp=timestamp,
            )
            result["tool_call_id"] = call_id

        audit_record = result.get("audit") or _audit_from_result(
            result, tenant_id, actor, timestamp
        )
        if provider:
            audit_record["provider"] = provider
        if model:
            audit_record["model"] = model
        audit_record.setdefault("field_id", field_id)
        # V58.2b — sanitize the result before it re-enters the model context (tool-result
        # prompt-injection / poisoning defence). Pending-approval envelopes are NOT sanitized:
        # they carry approval metadata (approval_id/input_hash) the UI needs verbatim and are
        # never fed back to the LLM as tool output.
        if result.get("outcome") != OUTCOME_PENDING_APPROVAL:
            result = tool_governance.sanitize_tool_result(result)
        _record_audit(result, audit_record, audit_saver)
        results.append(result)
        handled += 1

    return {
        "tool_calls": results,
        "pending_approvals": pending,
        "truncated": truncated,
        "handled_count": handled,
        "budget_exhausted": budget_exhausted,
    }


def _record_audit(result: dict[str, Any], record: dict[str, Any], saver: AuditSaver | None) -> None:
    if not emit_audit(record, saver):
        result[TOOL_AUDIT_UNCONFIRMED] = True


def audit_unreadable_answer(
    audit_saver: AuditSaver | None,
    *,
    tenant_id: str,
    actor: str,
    timestamp: str,
    provider: str,
    model: str,
) -> None:
    """A provider answer nested too deeply to parse: no call in it ran, and none can be named."""
    result = tool_governance.malformed_result(
        "unreadable_provider_answer", "", tool_governance.TOOL_ARGUMENTS_MALFORMED
    )
    record = _audit_from_result(result, tenant_id, actor, timestamp)
    emit_audit({**record, "provider": provider, "model": model}, audit_saver)


def _audit_from_result(
    result: dict[str, Any], tenant_id: str, actor: str, timestamp: str
) -> dict[str, Any]:
    """سجلّ تدقيق للنتائج التي لا تحمل واحداً (خصوصاً طلبات الموافقة)."""
    params = result.get("params") if isinstance(result.get("params"), dict) else {}
    return {
        "tool": result.get("tool"),
        "params": params,
        "tenant_id": str(tenant_id),
        "actor": str(actor),
        "outcome": result.get("outcome"),
        "risk": result.get("risk"),
        "capability": result.get("capability"),
        "timestamp": timestamp,
        "field_id": result.get("field_id") or params.get("field_id"),
        "input_hash": result.get("input_hash"),
        "result_summary": result.get("result_summary") or result.get("reason"),
        "result": {"reason": result.get("reason"), "approval_id": result.get("approval_id")},
    }
