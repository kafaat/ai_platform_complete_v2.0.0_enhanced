"""عقد تدقيق استدعاءات أدوات الوكيل (V55 — Agricultural Agent Harness).

كلّ استدعاء أداة (tool call) يجب أن يُدوَّن: أيّ أداة، بأيّ وسائط (مُنقَّحة)، بأيّ قدرة
وخطورة، من أيّ مستأجِر/فاعل، ما نتيجته، ومن وافق (للعالية). هذا الملفّ يعرّف **شكل**
السجلّ وتطبيعه وتنقيح وسائطه — عقد صرف. كتابته في القاعدة (جدول تدقيق) تأتي في مرحلة
تالية؛ هنا نضمن الشكل والتنقيح الحتميّين ليصمدا عبر الطبقات.
"""

from __future__ import annotations

import re
from typing import Any

from shared.ai.tool_registry import get_tool

# نتائج استدعاء الأداة القانونيّة.
OUTCOME_EXECUTED = "executed"
OUTCOME_PENDING_APPROVAL = "pending_approval"
OUTCOME_DENIED = "denied"  # قدرة مفقودة أو سياسة تمنع
OUTCOME_FAILED = "failed"
OUTCOMES: tuple[str, ...] = (
    OUTCOME_EXECUTED,
    OUTCOME_PENDING_APPROVAL,
    OUTCOME_DENIED,
    OUTCOME_FAILED,
)

# مفاتيح وسائط لا تُدوَّن أبداً بقيمتها (تُخفى) — أسرار/رموز.
_SECRET_PARAM_HINTS = ("token", "secret", "api_key", "apikey", "password", "authorization")
# Depth guard: a deep or circular structure is cut, never passed on unredacted.
_MAX_REDACT_DEPTH = 6
# A whole run of an address's characters, with its domain if one follows. Looking for the run and
# the "@" together starts again at every character of a long run without one: 128 000 characters
# took 13 seconds, with the service's only thread of Python held.
_EMAIL_RUN = re.compile(r"[A-Za-z0-9._%+-]+(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})?")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def mask_emails(text: str) -> str:
    """Replace every e-mail address, in time proportional to the text."""
    if "@" not in text:
        return text
    return _EMAIL_RUN.sub(lambda run: "[redacted-email]" if run[1] else run[0], text)


def redact_value(value: Any, *, depth: int = 0) -> Any:
    """تنقيحٌ **متداخل** — القواميسُ والقوائمُ تُنقَّح إلى العمق لا السطحَ وحدَه."""
    if depth > _MAX_REDACT_DEPTH:
        return "[redacted-depth]"
    if isinstance(value, dict):
        return redact_params(value, depth=depth + 1)
    if isinstance(value, (list, tuple)):
        return [redact_value(v, depth=depth + 1) for v in value]
    if isinstance(value, str):
        return _UUID_RE.sub("[redacted-id]", mask_emails(value))
    return value


def redact_params(params: dict[str, Any] | None, *, depth: int = 0) -> dict[str, Any]:
    """يُنقّح وسائط الأداة قبل التدقيق: يُخفي القيم السرّيّة بالاسم، ويُقنّع البريد/
    المعرّفات الكونيّة في القيم النصّيّة. لا يُسرّب أسراراً إلى سجلّ التدقيق.

    **العطلُ الذي وُجِد هذا لأجله (D04-أ):** كان التنقيحُ يمرّ على المستوى الأوّل
    فقط. فـ``params.nested.api_key`` يبقى في سجلّ التدقيق بنصّه، وكذلك ما يقع تحت
    قائمةٍ أو قاموسٍ متداخل. وسرٌّ في الطبقة الثانية مكشوفٌ كسرٍّ في الأولى سواءً.

    A model names the arguments too: an address or an identifier used as a *name* is masked like
    one used as a value. Two names masked alike both stay, the later one numbered.
    """
    out: dict[str, Any] = {}
    taken: dict[str, int] = {}  # a name's last number: thousands masked alike are counted once
    for key, value in (params or {}).items():
        low = str(key).strip().lower()
        name = shown = _UUID_RE.sub("[redacted-id]", mask_emails(str(key)))
        seen = taken.get(name, 1)
        while shown in out:
            seen += 1
            shown = f"{name}#{seen}"
        taken[name] = seen
        if any(h in low for h in _SECRET_PARAM_HINTS):
            out[shown] = "[redacted]"
        else:
            out[shown] = redact_value(value, depth=depth)
    return out


def build_audit_record(
    *,
    tool_name: str,
    params: dict[str, Any] | None,
    tenant_id: str,
    actor: str,
    outcome: str,
    approved_by: str | None = None,
    timestamp: str,
) -> dict[str, Any]:
    """يبني سجلّ تدقيق قانونيّاً لاستدعاء أداة (يُمرَّر ``timestamp`` من الخارج —
    لا وقت داخليّ كي يبقى حتميّاً وقابلاً لإعادة التشغيل).

    يشتقّ ``risk``/``capability``/``requires_approval`` من السجلّ الرسميّ (لا يثق بمُدخَل
    المستدعي فيها). أداة مجهولة ⇒ خطورة عالية وموافقة مطلوبة (fail-closed)."""
    if outcome not in OUTCOMES:
        outcome = OUTCOME_FAILED
    tool = get_tool(tool_name)
    return {
        "tool": tool_name,
        "known_tool": tool is not None,
        "risk": tool.risk if tool else "high",
        "capability": tool.capability if tool else None,
        "requires_approval": tool.requires_approval if tool else True,
        "mutating": tool.mutating if tool else True,
        "params": redact_params(params),
        "tenant_id": str(tenant_id),
        "actor": str(actor),
        "outcome": outcome,
        "approved_by": approved_by,
        "timestamp": timestamp,
    }
