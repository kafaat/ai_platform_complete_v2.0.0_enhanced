"""بوّابة الموافقة البشريّة + إدامة تدقيق الأدوات (V55 — المرحلة ٤).

الأفعال عالية الأثر لا تُنفَّذ بقرار النموذج وحده: المنفّذ (المرحلة ٢) يُرجِع
``pending_approval``؛ هنا نُنشئ **طلب موافقة** يُدِيمه إنسان يقبله أو يرفضه، وكلّ ذلك
(وكلّ استدعاء أداة) يُدوَّن في سجلّ ``agent_tool_audit`` الدائم (v126، append-only).

دوالّ صرفة + حاقن إدامة (لا قاعدة في الاختبار). ``timestamp`` يُمرَّر من الخارج
(حتميّ). الوسائط تُنقَّح دائماً قبل الحفظ (لا أسرار في التدقيق).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import uuid
from collections.abc import Callable
from typing import Any

from shared.ai.tool_audit import redact_params as _redact
from shared.ai.tool_audit import redact_value as _redact_value

logger = logging.getLogger("ai_agronomist.approval")

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_DENIED)

# حاقن إدامة سجلّ التدقيق (يكتب صفّاً في agent_tool_audit). بلا حاقن ⇒ لا كتابة دائمة.
AuditSaver = Callable[["dict[str, Any]"], None]


def _stable_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except TypeError:
        return json.dumps(str(value), ensure_ascii=False)


def input_hash(params: dict[str, Any] | None) -> str:
    """بصمةٌ قانونيّةٌ على المدخل **الأصليّ** المعياريّ — لا على تمثيله المُنقَّح.

    **العطلُ الذي وُجِد هذا لأجله (D04-ب):** كانت البصمةُ تُؤخَذ بعد التنقيح، فـUUIDان
    **مختلفان** يصيران ``[redacted-id]`` كلاهما ⇒ **بصمةٌ واحدة لمدخلين مختلفين**.
    وهذا ليس تصادماً في SHA-256 بل **فقدانَ دلالةٍ قبل التجزئة**: البصمةُ تصلح
    لتجميع نصوصٍ مُنقَّحة، ولا تُثبِت أنّ الموافقةَ مربوطةٌ بالكيان الأصليّ نفسِه —
    وهي تُستعمَل هنا لذلك بالضبط.

    **والسرُّ لا يُسرَّب رغم البصم على الأصل:** يُستعمَل HMAC-SHA256 بمفتاحٍ خادميّ
    (``SAHOOL_AGENT_TOKEN``) حين يتوفّر، فلا يُخمَّن معرّفٌ حسّاسٌ من البصمة
    بقاموسٍ — والبصمةُ لا تُعيد المدخلَ في الحالتين.

    **حدُّ صدقٍ مُعلَن:** بلا مفتاحٍ مضبوطٍ تعود إلى SHA-256 عارية. فالمعرّفُ منخفضُ
    الإنتروبيا قد يُخمَّن حينئذٍ — والأثرُ مقايضةٌ واعية: بصمةٌ **صادقةٌ** قابلةٌ
    للتخمين أفضلُ من بصمةٍ **كاذبةٍ** تساوي بين مدخلين.
    """
    payload = _stable_json(params or {})
    key = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if key:
        return hmac.new(key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarize_result(result: Any, *, max_len: int = 240) -> str:
    """ملخّص قصير وآمن لنتيجة الأداة لأجل التدقيق/الشفافية، لا يحفظ كامل الحمولة."""
    if result is None:
        return "none"
    if isinstance(result, dict):
        keys = sorted(str(k) for k in result.keys())[:8]
        summary = {"type": "dict", "keys": keys}
        for preferred in ("field_id", "index", "layer", "ui_action", "ready", "state", "total"):
            if preferred in result:
                summary[preferred] = result.get(preferred)
        text = _stable_json(summary)
    elif isinstance(result, list):
        text = _stable_json({"type": "list", "count": len(result)})
    else:
        text = str(result)
    return text[:max_len]


def new_approval_id() -> str:
    """هويّةُ موافقةٍ **خادميّة** — لا تأتي من النموذج.

    **العطلُ الذي وُجِد هذا لأجله:** كانت الهويّةُ معرّفَ استدعاء الأداة من النموذج
    (``call.id`` أو ``req-{idx}``)، والمخزنُ يُفهرِس بها وحدَها. فمحادثتان تُنتجان ``req-0``
    — ولو لمستأجِرَين — تكتب إحداهما فوق موافقة الأخرى، ونموذجٌ يُعيد معرّفاً يُعيد فتح
    سجلٍّ مُقرَّر. معرّفُ النموذج يبقى في ``tool_call_id`` للتتبّع وحدَه.
    """
    return "apr_" + uuid.uuid4().hex


def build_approval_request(
    *,
    tool_call_id: str,
    tool_name: str,
    params: dict[str, Any] | None,
    tenant_id: str,
    actor: str,
    risk: str,
    capability: str | None,
    requested_at: str,
    approval_id: str | None = None,
) -> dict[str, Any]:
    """يُنشئ طلب موافقة معلَّقاً لأداة مؤجَّلة (وسائطه مُنقَّحة).

    ``id`` خادميٌّ (``new_approval_id``) ما لم يُمرَّر ``approval_id`` صراحةً من الخادم؛
    ``tool_call_id`` معرّفُ النموذج، للتتبّع فقط ولا يُفهرَس به.
    """
    return {
        "id": str(approval_id) if approval_id else new_approval_id(),
        "tool_call_id": str(tool_call_id),
        "tool": tool_name,
        "params": _redact(params),
        "input_hash": input_hash(params),
        "result_summary": "pending_human_approval",
        "tenant_id": str(tenant_id),
        "actor": str(actor),
        "risk": risk,
        "capability": capability,
        "status": STATUS_PENDING,
        "requested_at": requested_at,
        "decided_by": None,
        "decided_at": None,
        "deny_reason": None,
    }


def approve(request: dict[str, Any], *, approver: str, decided_at: str) -> dict[str, Any]:
    """يوافق على طلب معلَّق (لا يوافق على غير المعلَّق — حماية من الموافقة المزدوجة)."""
    if request.get("status") != STATUS_PENDING:
        raise ValueError(f"لا يمكن الموافقة على طلب حالته {request.get('status')}")
    updated = dict(request)
    updated.update(
        {"status": STATUS_APPROVED, "decided_by": str(approver), "decided_at": decided_at}
    )
    return updated


def deny(
    request: dict[str, Any], *, approver: str, decided_at: str, reason: str = ""
) -> dict[str, Any]:
    if request.get("status") != STATUS_PENDING:
        raise ValueError(f"لا يمكن رفض طلب حالته {request.get('status')}")
    updated = dict(request)
    updated.update(
        {
            "status": STATUS_DENIED,
            "decided_by": str(approver),
            "decided_at": decided_at,
            "deny_reason": reason,
        }
    )
    return updated


def emit_audit(record: dict[str, Any], saver: AuditSaver | None) -> bool:
    """يُدِيم سجلّ تدقيق (best-effort). يُنقّح الوسائط قبل الحفظ. فشل الحفظ لا يرفع
    استثناءً للمستدعي (التدقيق لا يجب أن يُعطّل المسار). يُرجِع نجاح الإدامة."""
    safe = dict(record)
    raw_params = record.get("params") if isinstance(record.get("params"), dict) else {}
    safe["params"] = _redact(raw_params)
    safe.setdefault("input_hash", input_hash(raw_params))
    safe.setdefault("result_summary", summarize_result(record.get("result")))
    # D04-ج — **النتيجةُ تُنقَّح أيضاً.** كانت `result` تُحفَظ خاماً، فبقي
    # `result.authorization` في السجلّ رغم أنّ `params` نُقِّحت. والسرُّ في النتيجة
    # مكشوفٌ كالسرّ في المدخل سواءً — والتنقيحُ يقع **قبل كلّ مخزن** لا في مُعِينٍ
    # قد يتجاوزه مُستدعٍ آخر.
    if "result" in safe:
        safe["result"] = _redact_value(safe["result"])
    if saver is None:
        return False
    try:
        saver(safe)
        return True
    except Exception as exc:  # التدقيق best-effort — لا يُعطّل استدعاء الأداة.
        logger.warning("فشل إدامة تدقيق الأداة %s: %s", record.get("tool"), type(exc).__name__)
        return False
