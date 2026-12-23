#!/usr/bin/env python3
"""
Advisory Skill Library for SAHOOL Supervisor Agent
Handles: Pest/disease ID · General agricultural advice · Q&A

الصدق التشغيليّ (راجع CLAUDE.md):
- مسار الآفات/الأمراض لا يملك جدولاً محليّاً ولا يسمّي أيّ منتج كيميائيّ (scout-12): يستخرج
  رموز الأعراض من نصّ المزارع ويستدعي مالك التشخيص الوحيد، المنصّة ``POST /api/v1/diagnose``
  (قواعد أعراض شفّافة، غير مُعايَرة). الردّ مرشّحون + خطوة تأكيد، بلا مادّة ولا جرعة.
  لا VLM ولا LLM في هذا المسار.
- مسار النصيحة العامّة (RAG-01) لا يملك استرجاعاً ولا توليداً ولا سياسة أدلّة: يسأل مالكها
  الوحيد، المستشار الزراعيّ ``POST {AI_AGRONOMIST_URL}/v1/chat``، الذي يسترجع عبر
  ``rag-retrieval`` (هجين Qdrant+BM25) ويطبّق مظروف السياسة وكفاية الأدلّة المؤرَّخة ومدقّق
  الادعاءات المهيكلة، ويُثبت التحقّق عند المالك قبل أن يعلن ``validated_structured_facts``.
  يُنشَر ``answer_ar`` كما أعاده المستشار فقط حين يُعلن التحقّق ويطابق المستأجر والحقل
  المطلوبين؛ وإلّا يُجيب القالب بصدق حاملاً حالة المستشار. لا استدعاء لـlocal-ai-rag هنا.
"""

import logging
import os
import re
import unicodedata
from typing import Any

import httpx
from mcp_client import MCPClient

logger = logging.getLogger("supervisor.advisory")

# عنوان المستشار الزراعيّ (مالك سياسة الأدلّة). غيابه ⇒ لا وصل، قوالب فقط.
AI_AGRONOMIST_URL = os.getenv("AI_AGRONOMIST_URL", "").strip()
# مهلة قصيرة: الوصل fail-soft — لا نُعطّل المشرف بانتظار مستشار بطيء أو متعطّل.
AI_AGRONOMIST_TIMEOUT_S = float(os.getenv("AI_AGRONOMIST_TIMEOUT_S", "15.0"))
# مهلة استدعاء تشخيص المنصّة؛ تجاوزها يرفع httpx.TimeoutException فيتدهور المسار بصدق.
DIAGNOSE_TIMEOUT_S = float(os.getenv("PLATFORM_DIAGNOSE_TIMEOUT_S", "10.0"))
# Closing line of every fixed template: why it states no figure, and whom to ask.
_NO_REVIEWED_FIGURES_AR = (
    "لا تُذكَر هنا أرقام أو مواعيد أو جرعات لعدم توفّر مصدر مُراجَع لها في هذه القناة؛ "
    "راجِع مهندساً زراعيّاً مختصّاً لتحديدها لحقلك."
)
# The only advisor outcome this skill publishes: the advisor's owner-verified structured facts.
_PUBLISHED_GENERATION_STATUS = "validated_structured_facts"


def advisory_source(advisor_url: str | None, published: bool) -> str:
    """دالّة نقيّة لاختيار وسم المصدر — قابلة للاختبار وحدويّاً.

    تُرجِع "ai-agronomist" فقط حين يكون الوصل مُفعّلاً (advisor_url غير فارغ) **و** اجتاز
    ردّ المستشار بوّابة النشر (published). فيما عدا ذلك تُرجِع "template".
    """
    if advisor_url and published:
        return "ai-agronomist"
    return "template"


async def _ask_advisor(
    question: str,
    *,
    tenant_id: str,
    field_id: str,
    bearer: str,
    user_id: str | None = None,
    crop: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """POST the question to the advisor's ``/v1/chat``; never raises.

    Returns ``(reply, "")`` for an HTTP 200 JSON object, else ``(None, status)`` where
    status is ``advisor_unavailable`` (transport, timeout, 5xx) or ``advisor_rejected``
    (any other HTTP status, or a body that is not a JSON object). The tenant header is the
    caller's verified tenant; ``current_field_state`` is never sent, so the advisor binds
    the field from its owner with the delegated caller bearer.
    """
    headers = {
        "Content-Type": "application/json",
        "X-Tenant-Id": tenant_id,
        "Authorization": f"Bearer {bearer}",
    }
    if user_id:
        headers["X-User-Id"] = str(user_id)
    body: dict[str, Any] = {"question": question, "field_id": field_id}
    if isinstance(crop, str) and crop:
        body["crop"] = crop
    try:
        async with httpx.AsyncClient(timeout=AI_AGRONOMIST_TIMEOUT_S) as client:
            resp = await client.post(
                f"{AI_AGRONOMIST_URL.rstrip('/')}/v1/chat", json=body, headers=headers
            )
    except Exception as exc:  # noqa: BLE001 — fail-soft: any transport failure ⇒ templates
        logger.warning("advisory: ai-agronomist unreachable (templates): %s", type(exc).__name__)
        return None, "advisor_unavailable"
    if resp.status_code != 200:
        logger.warning("advisory: ai-agronomist answered HTTP %s (templates)", resp.status_code)
        return None, "advisor_unavailable" if resp.status_code >= 500 else "advisor_rejected"
    try:
        reply = resp.json()
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        logger.warning("advisory: ai-agronomist reply is not a JSON object (templates)")
        return None, "advisor_rejected"
    return reply, ""


def _publishable_answer(reply: dict[str, Any], *, tenant_id: str, field_id: str) -> str | None:
    """The advisor's ``answer_ar`` when every publication gate holds, else None.

    The advisor is the single owner of the evidence policy: it decides whether an answer
    is validated. This skill only checks that the reply is that decision, for this caller's
    tenant and this field — it never re-derives or upgrades the advisor's verdict.
    """
    answer = reply.get("answer_ar")
    if (
        reply.get("status") == "ok"
        and reply.get("tenant_id") == tenant_id
        and reply.get("field_id") == field_id
        and reply.get("generation_status") == _PUBLISHED_GENERATION_STATUS
        and reply.get("generation_surfaced") is True
        and isinstance(answer, str)
        and answer.strip()
    ):
        return answer
    return None


def _evidence_labels(evidence_ids: Any) -> list[str]:
    """The advisor's evidence ids, strings only, in order, without duplicates."""
    labels: list[str] = []
    for item in evidence_ids if isinstance(evidence_ids, list) else []:
        if isinstance(item, str) and item.strip() and item not in labels:
            labels.append(item)
    return labels


# ── التشخيص عبر مالكه (scout-12) ──────────────────────────────────────────────────
# Free-text cues -> the platform's symptom codes (api/disease_diagnosis.list_symptoms).
# Codes only: this table names no pest, disease or product. A unit test pins every code
# to the platform catalog so the two cannot drift apart silently.
_SYMPTOM_CUES: dict[str, tuple[str, ...]] = {
    "insects_on_leaves": ("حشره", "حشرات", "insect", "aphid", "bug"),
    "sticky_honeydew": ("ندوه عسليه", "عسليه", "لزج", "honeydew", "sticky"),
    "curled_leaves": ("ملتفه", "التفاف", "ملتويه", "curled"),
    "ants_present": ("نمل", "ants"),
    "orange_pustules": ("بثور", "pustule"),
    "powder_on_touch": ("مسحوق عند اللمس",),
    "orange_powder_underside": ("مسحوق برتقالي",),
    "yellow_spots_upperside": ("بقع صفراء",),
    "leaf_yellowing": ("اصفرار", "اوراق صفراء", "yellowing", "yellow leaves"),
    "general_yellowing": ("اصفرار عام",),
    "interveinal_chlorosis": ("بين العروق", "interveinal"),
    "young_leaves_affected": ("الاوراق الحديثه", "اوراق حديثه", "young leaves"),
    "old_leaves_affected": ("الاوراق القديمه", "اوراق قديمه", "old leaves"),
    "stunted_growth": ("تقزم", "متقزم", "stunted"),
    "small_leaves": ("اوراق صغيره", "small leaves"),
    "short_internodes": ("سلاميات قصيره",),
    "leaf_drop": ("تساقط", "leaf drop"),
    "wilting": ("ذبول", "ذابل", "wilt"),
    "leaf_curl": ("تجعد", "leaf curl"),
    "dry_soil": ("تربه جافه", "dry soil"),
    "midday_drooping": ("الظهيره",),
    "leaf_tip_burn": ("احتراق اطراف", "حرق اطراف", "tip burn"),
    "white_soil_crust": ("قشره بيضاء", "salt crust"),
    "alkaline_soil": ("تربه قلويه", "alkaline"),
}

# Crop words -> the rule keys the platform matches (it also resolves aliases itself).
_CROP_WORDS: dict[str, str] = {
    "قمح": "wheat",
    "wheat": "wheat",
    "شعير": "barley",
    "barley": "barley",
    "بن": "coffee",
    "قهوه": "coffee",
    "coffee": "coffee",
    "قات": "qat",
    "qat": "qat",
    "حمضيات": "citrus",
    "citrus": "citrus",
}
_CLITICS = ("وال", "بال", "فال", "كال", "لل", "ال")


def _fold(text: str) -> str:
    """Lower-case, NFKC, no diacritics/tatweel, alef/ya/ta-marbuta folded."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[\u0640\u064b-\u065f\u0670]", "", text)
    return text.translate(str.maketrans("أإآٱىة", "اااايه"))


def _cue_in(cue: str, folded: str) -> bool:
    """Arabic cues match inside clitic-prefixed words; Latin cues need a word start
    ("ants" must not fire inside "plants", nor "bug" inside "debug")."""
    if cue.isascii():
        return re.search(r"(?<![a-z])" + re.escape(cue), folded) is not None
    return cue in folded


def _extract_symptoms(query: str) -> list[str]:
    folded = _fold(query)
    return sorted(
        code for code, cues in _SYMPTOM_CUES.items() if any(_cue_in(c, folded) for c in cues)
    )


def _extract_crop(query: str, context: dict[str, Any]) -> str:
    for token in re.findall(r"\w+", _fold(query)):
        for clitic in _CLITICS:
            if token.startswith(clitic) and len(token) - len(clitic) >= 2:
                token = token[len(clitic) :]
                break
        if token in _CROP_WORDS:
            return _CROP_WORDS[token]
    crop = context.get("crop") if isinstance(context, dict) else None
    return crop.strip()[:64] if isinstance(crop, str) else ""


def _diagnosis_reply(intent: str, payload: Any) -> dict[str, Any]:
    """Whitelist the owner's fields; product names, doses and free keys never pass."""
    if not isinstance(payload, dict) or not isinstance(payload.get("candidates"), list):
        raise httpx.DecodingError("diagnose: unexpected response shape")
    candidates = []
    for item in payload["candidates"][:3]:
        if not isinstance(item, dict) or not isinstance(item.get("name_ar"), str):
            continue
        score = item.get("score", item.get("confidence"))
        candidates.append(
            {
                "issue_code": str(item.get("issue_code") or "")[:64],
                "name_ar": item["name_ar"][:80],
                "category": str(item.get("category") or "")[:32],
                "score": score if isinstance(score, (int, float)) else None,
                "score_semantics": "rule_match",
                "is_calibrated": False,
            }
        )
    next_step = payload.get("next_step_ar")
    lines = ["🔎 **تشخيص أوّلي بقواعد الأعراض (ليس قاطعاً):**"]
    for c in candidates:
        pct = f" — درجة تطابق أعراض {c['score']:.0%} (غير مُعايَرة)" if c["score"] else ""
        lines.append(f"• {c['name_ar']}{pct}")
    if not candidates:
        lines.append("• لا تطابق واضح مع الأعراض الموصوفة.")
    if isinstance(next_step, str) and next_step.strip():
        lines.append(f"الخطوة التالية: {next_step.strip()[:400]}")
    for note in (payload.get("advisory_notes_ar") or [])[:3]:
        if isinstance(note, str) and note.strip():
            lines.append(f"ملاحظة: {note.strip()[:200]}")
    lines.append("لا تُستخدَم أيّ مادّة مكافحة قبل تأكيد التشخيص ووصفة من مهندس زراعيّ مختصّ.")
    return {
        "type": "diagnosis_preliminary",
        "intent": intent,
        "response": "\n".join(lines),
        "source": "platform-diagnose",
        "calibrated": False,
        # Information only: no product, no dose, nothing to execute or govern.
        "actionable": False,
        "structured": {
            "crop": payload.get("crop") if isinstance(payload.get("crop"), str) else "",
            "observed_symptoms": [
                s for s in payload.get("observed_symptoms") or [] if isinstance(s, str)
            ],
            "candidates": candidates,
            "producer": "sahool-platform:/api/v1/diagnose",
        },
        "sources": ["SAHOOL symptom rules (/api/v1/diagnose)"],
    }


async def _diagnose_via_platform(
    intent: str, query: str, field_id: str | None, context: dict[str, Any]
) -> dict[str, Any]:
    """Pest/disease questions go to the platform's diagnosis owner, never a local table."""
    unknown_type = "pest_unknown" if intent == "pest_id" else "disease_unknown"
    symptoms = _extract_symptoms(query)
    if not symptoms:
        return {
            "type": unknown_type,
            "response": (
                "لم أتعرّف على أعراض محدّدة في الوصف. صف ما تراه (مثل: حشرات على الأوراق، "
                "ندوة عسليّة، اصفرار، بثور برتقاليّة، ذبول) أو أنشئ نقطة استكشاف بصورة واضحة."
            ),
            "source": "template",
            "calibrated": False,
            "sources": [],
        }
    bearer = context.get("_platform_bearer")
    if not isinstance(bearer, str) or not bearer.strip():
        return {
            "type": "unavailable",
            "response": "تعذّر التشخيص الآن: يلزم طلب مُصادَق لاستدعاء خدمة التشخيص.",
            "source": "template",
            "calibrated": False,
            "structured": {"reason": "platform_bearer_required"},
            "sources": [],
        }
    platform = os.getenv(
        "PLATFORM_SERVICE_URL", os.getenv("PLATFORM_URL", "http://sahool-platform:8000")
    ).rstrip("/")
    body: dict[str, Any] = {"crop": _extract_crop(query, context), "symptoms": symptoms}
    if field_id:
        body["field_id"] = str(field_id)
    # Transport/HTTP errors propagate: the route turns them into its degraded reply
    # (confidence 0), never into a guessed diagnosis or a product name.
    async with httpx.AsyncClient(timeout=DIAGNOSE_TIMEOUT_S) as client:
        resp = await client.post(
            f"{platform}/api/v1/diagnose",
            json=body,
            headers={"Authorization": f"Bearer {bearer}"},
        )
    resp.raise_for_status()
    return _diagnosis_reply(intent, resp.json())


class AdvisorySkill:
    """
    Domain skill for agricultural advisory and pest/disease identification.

    التنفيذ الفعليّ: الآفات/الأمراض عبر تشخيص المنصّة بقواعد الأعراض (/api/v1/diagnose)
    بلا أسماء منتجات، والنصيحة العامّة عبر المستشار الزراعيّ (مالك سياسة الأدلّة) ولا يُنشَر
    منه إلّا ما أعلن تحقّقه للمستأجر والحقل المطلوبين، وإلّا فالقوالب. لا يوجد تكامل VLM.
    """

    def __init__(self, mcp_client: MCPClient):
        self.mcp = mcp_client

    async def execute(  # ✅ timeout + fallback added
        self,
        intent: str,
        query: str = "",
        field_id: str | None = None,
        user_id: str = "",
        tenant_id: str = "",
        context: dict[str, Any] = None,
        objectives: list[str] = None,
    ) -> dict[str, Any]:

        if intent in {"pest_id", "disease_id"}:
            # No local pest/disease table and no product names: the platform's
            # symptom-rule diagnosis (/api/v1/diagnose) is the single owner.
            return await _diagnose_via_platform(intent, query, field_id, context or {})

        elif intent == "general_advice":
            # RAG-01: the advisor (ai-agronomist /v1/chat) owns retrieval, the evidence
            # policy and validation. Without its URL, the caller's verified bearer or a
            # field, nothing is asked and the honest templates below answer.
            bound_context = context or {}
            bearer = bound_context.get("_platform_bearer")
            crop = bound_context.get("crop")
            generation_status = "not_attempted"
            fallback_meta: dict[str, Any] = {}
            if AI_AGRONOMIST_URL and bearer and field_id and tenant_id:
                reply, failure = await _ask_advisor(
                    query,
                    tenant_id=tenant_id,
                    field_id=field_id,
                    bearer=bearer,
                    user_id=user_id or None,
                    crop=crop if isinstance(crop, str) else None,
                )
                if reply is None:
                    generation_status = failure
                else:
                    answer = _publishable_answer(reply, tenant_id=tenant_id, field_id=field_id)
                    if advisory_source(AI_AGRONOMIST_URL, answer is not None) == "ai-agronomist":
                        # Published as the advisor returned it: its text, status and evidence.
                        return {
                            "type": "general_advice",
                            "response": answer,
                            "source": "ai-agronomist",
                            "calibrated": False,
                            "ai_generated": True,
                            "generation_status": reply["generation_status"],
                            "mode": reply.get("mode"),
                            "sources": _evidence_labels(reply.get("evidence_ids")),
                            "rag_available": reply.get("rag_available"),
                            **(
                                {"rag_unavailable_reason": reply["rag_unavailable_reason"]}
                                if isinstance(reply.get("rag_unavailable_reason"), str)
                                else {}
                            ),
                        }
                    status = reply.get("generation_status")
                    echo_ok = (
                        reply.get("tenant_id") == tenant_id and reply.get("field_id") == field_id
                    )
                    if reply.get("status") != "ok" or not echo_ok:
                        # Not this caller's reply: none of its fields is carried further.
                        logger.warning("advisory: ai-agronomist reply out of scope (templates)")
                        generation_status = "advisor_rejected"
                    else:
                        generation_status = (
                            status if isinstance(status, str) and status else "advisor_rejected"
                        )
                        if generation_status == _PUBLISHED_GENERATION_STATUS:
                            # Claimed validated but not surfaced or empty: not publishable.
                            generation_status = "advisor_rejected"
                        fallback_meta["rag_available"] = reply.get("rag_available")
                        reason = reply.get("rag_unavailable_reason")
                        if isinstance(reason, str) and reason:
                            fallback_meta["rag_unavailable_reason"] = reason

            # ── ارتداد القوالب (المصدر الافتراضيّ الصادق) ──────────────────────────
            # No figure, month, count or time of day is stated here: a fixed template cites
            # no reviewed source (`sources == []`). Those slots stay empty until an agronomist
            # supplies reviewed content; the text says so and refers the farmer to one.
            advice_templates = {
                "زراعة قمح": "🌾 **زراعة القمح في اليمن:**\n• الصنف: الحمداني أو البيضاني\n• التسميد: حسب تحليل تربة معتمد ووصفة تسميد مراجعة للحقل (لا جرعة عامة)",
                "ري ذكي": "💧 **الري الذكي:**\n• استخدم مقياس رطوبة التربة\n• تجنب الري عند توقع أمطار",
                "تسميد": "🧪 **التسميد المتوازن:**\n• حلل التربة أولاً\n• NPK حسب المحصول والمرحلة\n• لا تفرط في النيتروجين — يؤخر النضج\n• استخدم السماد العضوي مع الكيميائي\n• التسميد الجوري أفضل من البث",
                "حصاد": "🚜 **نصائح الحصاد:**\n• راقب رطوبة الحبوب\n• تخزين في صوامع نظيفة\n• راقب درجة الحرارة في المخزن",
            }

            for keyword, template in advice_templates.items():
                if keyword in query:
                    return {
                        "type": "general_advice",
                        "response": f"{template}\n{_NO_REVIEWED_FIGURES_AR}",
                        "source": "template",
                        "calibrated": False,
                        "generation_status": generation_status,
                        **fallback_meta,
                        # A fixed template is not drawn from a knowledge base or FAO guidance.
                        "sources": [],
                    }

            return {
                "type": "general_advice",
                "response": (
                    "شكراً على سؤالك. أنا أعمل على توسيع قاعدة المعرفة. للاستفسارات المحددة، "
                    f"يرجى التواصل مع فريق SAHOOL.\n{_NO_REVIEWED_FIGURES_AR}"
                ),
                "source": "template",
                "calibrated": False,
                "generation_status": generation_status,
                **fallback_meta,
                "sources": [],
            }

        else:
            return {"type": "error", "response": f"نوعية استعلام استشاري غير معروفة: {intent}"}
