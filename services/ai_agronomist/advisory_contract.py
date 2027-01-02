"""advisory_contract.py — مظروف استجابة استشاريّة **مُهيكَل ومُتحقَّق** فوق ``answer_ar``.

M2 (تدقيق خارجيّ): النصّ الحرّ للمستشار تفسيريّ لكنّه غير مُهيكَل. هذا يشتقّ مظروفاً ثابت
الشكل من الاستجابة المُؤرَّضة القائمة (أدلّة/ثقة/موافقات) — **منطق صرف، بلا استدعاء نموذج**.

**صدق حاسم:**
  • القرار (``decision``) **لا يخترعه النموذج** أبداً — الافتراضيّ ``advisory_only`` (المستشار
    تفسيريّ)؛ لا يُقبَل ``go/caution/no_go`` إلّا من مُستدعٍ موثوق (محرّك قرار)، لا من نصّ AI.
  • ``evidence_used``/``evidence_missing`` من الأدلّة الفعليّة في الاستجابة (لا تلفيق).
  • ``requires_human_review`` **fail-safe**: افتراضه المراجعة عند أيّ فعل/غموض/نقص دليل.
  • غيابُ المراجع (``rag_available`` ليس ``True``) وسجلُّ تدقيقٍ لم يُؤكَّد حفظُه
    (``audit_event.status`` ليس ``recorded``) يُسمَّيان برمزٍ ثابت ويفرضان المراجعة — الحالةُ
    الصامتة الوحيدة هي المؤكَّدة، والمفتاحُ الغائب أو الشاذّ ليس تأكيداً.
  • سلطة القرار تبقى ``field_intelligence_coordinator`` (لا AI).
"""

from __future__ import annotations

import re
from typing import Any

from shared.ai.tool_registry import get_tool

_DECISIONS = ("advisory_only", "no_go", "caution", "go")
_DEFAULT_CONFIDENCE_FLOOR = 0.6
_SUMMARY_MAX = 400

# Stable codes the web and mobile label maps key on. Only a code-shaped reason is echoed
# after ``references_unavailable:``; free text (a body, a URL) never is.
_REFERENCES_UNAVAILABLE = "references_unavailable"
_REFERENCES_UNVERIFIED = "references_unverified"
_REASON_CODE = re.compile(r"[A-Za-z0-9_]{1,64}")
_AUDIT_RECORDED = "recorded"
_AUDIT_NOT_SAVED_CODES = {
    "not_persisted": "audit_record_not_persisted",
    "unconfirmed": "audit_record_unconfirmed",
    "failed": "audit_record_failed",
    "skipped": "audit_record_skipped",
}


def _clamp01(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return max(0.0, min(1.0, f))


def _str_list(v: Any) -> list[str]:
    if not isinstance(v, (list, tuple)):
        return []
    return [str(x) for x in v if isinstance(x, (str, int, float)) and str(x).strip()]


def _coerce_decision(decision: Any) -> str:
    """يقبل قراراً **فقط** من مُستدعٍ موثوق (محرّك قرار). غيره/شاذّ ⇒ ``advisory_only``."""
    d = str(decision or "").strip().lower()
    return d if d in _DECISIONS else "advisory_only"


def _reference_codes(response: dict[str, Any]) -> list[str]:
    """References (RAG) are context, not evidence used: only their absence is named here."""
    available = response.get("rag_available")
    if available is True:
        return []
    if available is not False:
        return [_REFERENCES_UNVERIFIED]
    codes = [_REFERENCES_UNAVAILABLE]
    reason = response.get("rag_unavailable_reason")
    if isinstance(reason, str) and _REASON_CODE.fullmatch(reason):
        codes.append(f"{_REFERENCES_UNAVAILABLE}:{reason}")
    return codes


def _audit_code(response: dict[str, Any]) -> str | None:
    """None only when the runtime reports the advice event as recorded."""
    event = response.get("audit_event")
    status = event.get("status") if isinstance(event, dict) else None
    if status == _AUDIT_RECORDED:
        return None
    if isinstance(status, str) and status in _AUDIT_NOT_SAVED_CODES:
        return _AUDIT_NOT_SAVED_CODES[status]
    return _AUDIT_NOT_SAVED_CODES["unconfirmed"]


def _evidence_missing(response: dict[str, Any], evidence_used: list[str]) -> list[str]:
    """أسباب نقص الدليل (صريحة، لا تلفيق): فجوات مُعلَنة + غياب تأريض + جاهزيّة السياق."""
    out: list[str] = []
    for gap in response.get("knowledge_gaps") or []:
        if isinstance(gap, dict) and gap.get("key"):
            out.append(f"gap:{gap['key']}")
        elif isinstance(gap, str) and gap.strip():
            out.append(f"gap:{gap}")
    if not evidence_used:
        out.append("no_grounding_evidence")
    readiness = response.get("ai_context_pack_readiness")
    if isinstance(readiness, str) and readiness and readiness != "ok":
        out.append(f"context_pack:{readiness}")
    elif isinstance(readiness, dict):
        # The platform's field AI context reports readiness as
        # ``{"complete": bool, "warnings": [...]}`` (routers/field_ai_context.py); a
        # string-only check never saw an incomplete pack. Missing or malformed readiness is
        # not accepted silently either.
        complete = readiness.get("complete")
        if complete is not True:
            out.append(
                "context_pack:incomplete" if complete is False else "context_pack:unverified"
            )
        warnings = readiness.get("warnings")
        if isinstance(warnings, list):
            out.extend(f"context_pack:{w}" for w in _str_list(warnings))
        elif warnings is not None:
            out.append("context_pack:warnings_invalid")
    out.extend(_reference_codes(response))
    annotations = response.get("annotations")
    held = annotations.get("unverified_seed_references") if isinstance(annotations, dict) else None
    for pointer in held if isinstance(held, list) else ():
        reason = pointer.get("generation_hold_reason") if isinstance(pointer, dict) else None
        code = (
            reason if isinstance(reason, str) and _REASON_CODE.fullmatch(reason) else "unverified"
        )
        out.append(f"reference_held:{code}")
    if (
        response.get("selected_imagery_date")
        and response.get("selected_imagery_scene_verified") is not True
    ):
        out.append("imagery_date_unverified")
    elif (
        response.get("selected_imagery_date")
        and response.get("selected_imagery_measurements_available") is False
    ):
        out.append("imagery_date_measurements_unavailable")
    calls = response.get("tool_calls")
    for call in calls if isinstance(calls, list) else ():
        if not isinstance(call, dict) or call.get("outcome") != "executed":
            continue
        name = call.get("tool")
        spec = get_tool(name) if isinstance(name, str) else None
        if spec is None or spec.requires_approval or call.get("requires_approval") is True:
            out.append("tool_execution_claim_requires_review")
            break
    # إزالة التكرار مع الحفاظ على الترتيب.
    seen: set[str] = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def _limitations(
    response: dict[str, Any], pending: list, conf: float | None, floor: float
) -> list[str]:
    lim: list[str] = []
    if not response.get("generation_provider"):
        # AI-GENERATION-ATTRIBUTED-TO-SUPPRESSED-OUTPUT-01: «مُعطَّل» ادّعاءٌ عن المحاولة لا عن العرض —
        # نموذجٌ حاول فأُخمِد خرجُه ليس نموذجاً غيرَ مُفعَّل.
        if response.get("generation_status") == "insufficient_dated_evidence":
            lim.append("imagery_date_measurements_unavailable")
        elif response.get("generation_status") == "answered_by_measurement":
            lim.append("answered_by_measurement_evidence_only")
        elif response.get("generation_status") == "measurement_receipt_unconfirmed":
            lim.append("measurement_receipt_unconfirmed")
        elif response.get("generation_status") == "attempted_failed":
            lim.append("generation_failed_evidence_only")
        elif response.get("generation_status") == "request_deadline_exceeded":
            lim.append("generation_deadline_exceeded_evidence_only")
        elif response.get("generation_status") == "blocked_by_policy":
            # بوّابةُ السياسة حجبت المزوِّد قبل المحاولة (ai_evidence_runtime.py:937) — ليس «غيرَ مُفعَّل».
            lim.append("generation_blocked_by_policy_evidence_only")
        elif response.get("generation_attempted_provider"):
            lim.append("generation_suppressed_evidence_only")
        else:
            lim.append("generation_disabled_evidence_only")  # لا نموذج مُفعَّل — جواب من الأدلّة.
    if pending:
        lim.append("proposed_actions_await_human_approval")
    if conf is None:
        lim.append("confidence_unavailable")
    elif conf < floor:
        lim.append("low_confidence")
    if response.get("tool_calls_truncated"):
        lim.append("tool_calls_truncated")
    if response.get("tool_audit_unconfirmed") is True:
        lim.append("tool_audit_unconfirmed")
    lim.extend(_reference_codes(response)[:1])
    audit_code = _audit_code(response)
    if audit_code:
        lim.append(audit_code)
    return lim


def build_advisory_envelope(
    response: Any,
    *,
    decision: str | None = None,
    confidence_floor: float = _DEFAULT_CONFIDENCE_FLOOR,
) -> dict[str, Any]:
    """يشتقّ مظروفاً استشاريّاً مُهيكَلاً من ``response`` (مخرَج نقطة الإجابة).

    ``decision`` يُمرَّر **فقط** من محرّك قرار موثوق (لا من النموذج)؛ افتراضه ``advisory_only``.
    الشكل مضمون: ``decision`` ضمن التعداد · ``confidence`` None أو 0..1 · القوائم قوائم ·
    ``requires_human_review`` منطقيّ. مدخل شاذّ ⇒ مظروف متحفّظ (advisory_only + مراجعة مطلوبة).
    """
    r = response if isinstance(response, dict) else {}
    answer = str(r.get("answer_ar") or "").strip()
    summary = answer if len(answer) <= _SUMMARY_MAX else answer[: _SUMMARY_MAX - 1].rstrip() + "…"

    conf = _clamp01(r.get("confidence"))
    dec = _coerce_decision(decision)
    evidence_used = _str_list(r.get("evidence_ids")) or _str_list(r.get("evidence_sources"))
    pending = r.get("pending_approvals") if isinstance(r.get("pending_approvals"), list) else []
    evidence_missing = _evidence_missing(r, evidence_used)
    limitations = _limitations(r, pending, conf, confidence_floor)

    # fail-safe: أيّ فعل مقترَح، أو قرار غير استشاريّ، أو غموض/نقص دليل ⇒ مراجعة بشريّة.
    requires_human_review = bool(
        pending
        or dec != "advisory_only"
        or conf is None
        or conf < confidence_floor
        or evidence_missing
        # The planning figures of the reclamation block rest on unverified inputs, whatever was
        # asked beside them.
        or r.get("reclamation_evidence")
        or _audit_code(r)
        or r.get("tool_audit_unconfirmed") is True
    )

    return {
        "schema": "sahool.advisory_envelope/1",
        "summary": summary,
        "decision": dec,
        "confidence": conf,
        "evidence_used": evidence_used,
        "evidence_missing": evidence_missing,
        "limitations": limitations,
        "requires_human_review": requires_human_review,
        "decision_authority": str(r.get("decision_authority") or "field_intelligence_coordinator"),
    }
