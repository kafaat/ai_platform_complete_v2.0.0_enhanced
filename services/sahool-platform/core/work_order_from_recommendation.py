"""core/work_order_from_recommendation.py — رابط نقيّ: توصية ⇐ أمر عمل (FOES slice 2).

نظام تنفيذ عمليّات المزرعة (FOES) يحوّل **التوصيات** (recommendations / AI_SUGGESTION)
إلى **أوامر عمل** قابلة للتنفيذ. هذه الوحدة هي الرابط (mapper) النقيّ: تأخذ توصية
كقاموس (dict) وتُنتج قاموساً جاهزاً للإدراج (INSERT) في جدول `work_orders`.

نقيّ تماماً وحتميّ: لا I/O ولا قاعدة بيانات ولا حالة عالميّة — مجرّد تحويل صرف.
يُعاد استعمال ثوابت `WO_TYPES` من `core.work_order` (لا تُعاد تعريفها هنا).

النوع إمّا صريح (``wo_type`` ضمن ``WO_TYPES``) أو مُستنتَج بالرموز الكاملة عربيّاً وإنجليزيّاً —
والاستنتاج لا يُنتج نوعاً كيميائيّاً (رشّ/تسميد) ولا يُنتج شيئاً من نصٍّ منفيّ؛ إن تعذّر يُعاد
`None` (لا نخترع نوعاً).
"""

from __future__ import annotations

import re

from core.work_order import WO_TYPES

# ── الأنواع الكيميائيّة: لا تُستنتَج من نصّ حرّ أبداً ──
# الرشّ والتسميد يضعان مادّةً في الحقل. نوعٌ كهذا يأتي صريحاً (``wo_type``) من توصيةٍ مُخزَّنة
# مع سلسلة تشخيصها (diagnosis_ref/الموسم/المحصول) تفحصها نقطة الإنشاء — لا من مطابقة حروف:
# كان «لا ترش قبل تأكيد التشخيص» يصير أمر رشّ مخطَّطاً، و«كشف آفة: مكافحة…» رشّاً لا استكشافاً.
CHEMICAL_WO_TYPES: frozenset[str] = frozenset({"spraying", "fertilization"})

# ── الكلمات المفتاحيّة ⇐ نوع أمر العمل (رموزٌ كاملة لا أجزاء كلمات) ──
# المطابقة على الرمز بعد نزع التشكيل وأدوات الإلحاق (ال/و/ب/لل…): «ري» كان يطابق «تقرير».
_AR_TOKENS: dict[str, frozenset[str]] = {
    "irrigation": frozenset({"ري", "سقي", "سقاية", "ارواء", "إرواء"}),
    "scouting": frozenset({"فحص", "استكشاف", "كشف", "معاينة", "تفقد"}),
    "harvest": frozenset({"حصاد", "قطف", "جني"}),
}
_EN_PREFIXES: dict[str, tuple[str, ...]] = {
    "irrigation": ("irrigat",),
    "scouting": ("scout", "inspect"),
    "harvest": ("harvest",),
}
_EN_EXACT: dict[str, frozenset[str]] = {"irrigation": frozenset({"water", "watering"})}

# ما يدلّ على تدخّلٍ كيميائيّ في نصٍّ حرّ ⇒ لا استنتاج (يلزم wo_type صريح + سلسلة).
_CHEMICAL_AR = frozenset(
    {"رش", "ترش", "يرش", "مبيد", "مبيدات", "مكافحة", "تسميد", "سماد", "أسمدة", "اسمدة", "تغذية"}
)
_CHEMICAL_EN = ("spray", "pesticid", "fungicid", "insecticid", "herbicid", "fertili", "chemical")

# أدوات النفي/التحذير: نصٌّ منفيّ لا يُنتج نوع إجراء أبداً («تجنّب الري عند توقع أمطار»).
_NEGATION_AR = frozenset(
    {
        "لا",
        "لن",
        "ليس",
        "عدم",
        "بدون",
        "دون",
        "تجنب",
        "يجنب",
        "امتنع",
        "ممنوع",
        "يمنع",
        "أوقف",
        "اوقف",
        "توقف",
        "إيقاف",
        "ايقاف",
        "تأجيل",
        "تاجيل",
        "حظر",
    }
)
_NEGATION_EN = frozenset(
    {
        "no",
        "not",
        "dont",
        "don't",
        "never",
        "avoid",
        "stop",
        "skip",
        "postpone",
        "delay",
        "without",
        "hold",
        "cancel",
        "do-not",
    }
)
_AR_PREFIXES = ("وال", "بال", "فال", "كال", "لل", "ال", "و", "ب", "ف")
_DIACRITICS = re.compile("[\u064b-\u0652\u0670\u0640]")
_TOKEN = re.compile(r"[\w']+", re.UNICODE)


def _action_text(rec: dict) -> str:
    """يجمع الحقول الدالّة على الإجراء/النوع في نصّ واحد مُطبَّع (lower) للمطابقة."""
    parts: list[str] = []
    for key in ("action", "kind", "type", "category", "title"):
        value = rec.get(key)
        if isinstance(value, str):
            parts.append(value)
    return " ".join(parts).lower()


def _tokens(text: str) -> list[str]:
    # Preserve English contractions when copied from typographic text.
    normalized = text.replace("’", "'").replace("‘", "'").replace("ʼ", "'")
    return _TOKEN.findall(_DIACRITICS.sub("", normalized))


def _ar_forms(token: str) -> set[str]:
    """الرمز وأشكاله بعد نزع أداة إلحاقٍ واحدة (والجذع لا يقلّ عن حرفين)."""
    forms = {token}
    for prefix in _AR_PREFIXES:
        if token.startswith(prefix) and len(token) - len(prefix) >= 2:
            forms.add(token[len(prefix) :])
    return forms


def _is_negated(tokens: list[str]) -> bool:
    for token in tokens:
        if token in _NEGATION_EN:
            return True
        # Arabic conjunctions can attach directly to negation (ولا، فلا، وتجنب).
        # Strip only one of these two prefixes, then match the full negation token.
        forms = (token, token[1:]) if token.startswith(("و", "ف")) else (token,)
        if any(form in _NEGATION_AR or form.startswith("تجنب") for form in forms):
            return True
    return False


def _mentions_chemical(tokens: list[str]) -> bool:
    return any(t.startswith(_CHEMICAL_EN) or _ar_forms(t) & _CHEMICAL_AR for t in tokens)


def _keyword_type(tokens: list[str]) -> str | None:
    matched_types: set[str] = set()
    for wo_type in ("irrigation", "scouting", "harvest"):
        for t in tokens:
            if (
                t.startswith(_EN_PREFIXES[wo_type])
                or t in _EN_EXACT.get(wo_type, ())
                or _ar_forms(t) & _AR_TOKENS[wo_type]
            ):
                matched_types.add(wo_type)
                break
    # More than one action family is ambiguous; require an explicit type rather than
    # assigning an arbitrary work order by keyword priority.
    return next(iter(matched_types)) if len(matched_types) == 1 else None


def explicit_wo_type(rec: dict, requested: str | None = None) -> tuple[str | None, str | None]:
    """النوع الصريح: ``requested`` (حقل الطلب) أو ``rec["wo_type"]``. يُعيد (النوع، سبب الرفض)."""
    raw = requested if requested is not None else rec.get("wo_type")
    if raw is None:
        return None, None
    value = str(raw).strip().lower()
    if value not in WO_TYPES:
        return None, "unknown_wo_type"
    return value, None


# ما يُثبت أنّ التوصية المُخزَّنة نفسها تطلب هذا النوع الكيميائيّ (لا يكفي أن تخصّ الحقل والمحصول).
_SPRAY_EN = ("spray", "pesticid", "fungicid", "insecticid", "herbicid", "acaricid")
_SPRAY_AR = frozenset({"رش", "ترش", "يرش", "مبيد", "مبيدات", "مكافحة"})
_FERT_EN = ("fertili", "fertigat")
_FERT_AR = frozenset({"تسميد", "سماد", "أسمدة", "اسمدة"})


def stored_recommendation_authorizes(stored_rec, wo_type: str) -> bool:
    """هل تطلب التوصيةُ المُخزَّنة (صفّ الخادم، لا جسم الطلب) أمرَ ``wo_type`` الكيميائيّ؟

    صريحاً بـ``wo_type`` مطابق، أو بحقول الإجراء (action/kind/type/category/title) تذكر عائلة
    هذا النوع بلا نفي. النفي يمنع الترخيص حتى مع نوع صريح، والنوع الصريح المجهول يُرفض.
    توصيةٌ عن الري أو بلا إجراء، أو تطلب النوع الآخر، لا تأذن: معرّف توصيةٍ
    مُسلَّمة للحقل نفسه لا يكفي وحده لترخيص رشٍّ أو تسميد لم تطلبه.
    """
    if wo_type not in CHEMICAL_WO_TYPES or not isinstance(stored_rec, dict):
        return False
    # The stored row must not contradict its declaration with an explicit negation.
    # An invalid declaration is not permission to fall back to free-text matching.
    tokens = _tokens(_action_text(stored_rec))
    if _is_negated(tokens):
        return False
    declared, refusal = explicit_wo_type(stored_rec)
    if refusal is not None:
        return False
    if declared is not None:
        return declared == wo_type
    if not tokens:
        return False
    en, ar = (_SPRAY_EN, _SPRAY_AR) if wo_type == "spraying" else (_FERT_EN, _FERT_AR)
    return any(t.startswith(en) or _ar_forms(t) & ar for t in tokens)


def classify_recommendation(rec: dict, requested: str | None = None) -> tuple[str | None, str]:
    """(نوع أمر العمل أو None، السبب). لا يخترع نوعاً ولا يستنتج نوعاً كيميائيّاً من نصّ.

    الأسباب: ``explicit`` · ``inferred`` · ``unknown_wo_type`` · ``negated`` ·
    ``chemical_requires_explicit_type`` · ``not_inferable`` · ``no_action_text``.
    """
    wo_type, refusal = explicit_wo_type(rec, requested)
    if refusal:
        return None, refusal
    if wo_type is not None:
        return wo_type, "explicit"
    text = _action_text(rec)
    if not text.strip():
        return None, "no_action_text"
    tokens = _tokens(text)
    if _is_negated(tokens):
        return None, "negated"
    if _mentions_chemical(tokens):
        return None, "chemical_requires_explicit_type"
    inferred = _keyword_type(tokens)
    if inferred is None or inferred not in WO_TYPES:
        return None, "not_inferable"
    return inferred, "inferred"


def _infer_wo_type(rec: dict) -> str | None:
    """النوع المُستنتَج/الصريح أو ``None`` — غلافٌ متوافق فوق ``classify_recommendation``."""
    return classify_recommendation(rec)[0]


def _extract_recommendation_id(rec: dict) -> str | None:
    """يستخرج معرّف التوصية من `id` أو `recommendation_id` (نصّاً) أو `None`."""
    raw = rec.get("id")
    if raw is None:
        raw = rec.get("recommendation_id")
    return None if raw is None else str(raw)


_FREE_TEXT_KEYS = ("reason_ar", "reason", "quantity", "unit")


def _build_payload(rec: dict, wo_type: str | None = None) -> dict:
    """يبني حمولة (payload) أمر العمل من حقول التوصية الدالّة المتوفّرة فقط.

    للأنواع الكيميائيّة لا يُنقَل نصٌّ حرّ ولا كمّيّة/وحدة من جسم الطلب: اسم المبيد وجرعته
    يأتيان من التوصية المُخزَّنة وسلسلة تشخيصها، لا من قاموسٍ يكتبه العميل."""
    payload: dict = {}
    keys = ("priority", "due_date")
    if wo_type not in CHEMICAL_WO_TYPES:
        keys = _FREE_TEXT_KEYS + keys
    for key in keys:
        if key in rec and rec[key] is not None:
            payload[key] = rec[key]
    # G3 (F-D06): معرّف القرار حلقةٌ في سلسلة توصية ⇐ قرار ⇐ أمر عمل ⇐ مهمّة. كان يسقط هنا
    # فلا يُعرَف من أمر العمل أيّ قرارٍ أنتجه. يُحمَل نصّاً كما ورد (لا يُخترَع إن غاب).
    if rec.get("decision_id") is not None:
        payload["decision_id"] = str(rec["decision_id"])
    return payload


def recommendation_to_work_order(
    recommendation: dict, *, field_id: str, tenant_id: str, wo_type: str | None = None
) -> dict | None:
    """يحوّل توصية إلى قاموس أمر عمل جاهز للإدراج في `work_orders`، أو `None`.

    يُعيد قاموساً بالأعمدة: `tenant_id`, `field_id`, `wo_type`, `status='planned'`,
    `recommendation_id`, `payload`. إن تعذّر استنتاج `wo_type` من التوصية يُعاد `None`
    (لا نخترع نوعاً). ``wo_type`` الصريح (حقل الطلب) يتقدّم على ما في القاموس. نقيّ: لا I/O.
    """
    wo_type, _reason = classify_recommendation(recommendation, wo_type)
    if wo_type is None:
        return None
    return {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "wo_type": wo_type,
        "status": "planned",
        "recommendation_id": _extract_recommendation_id(recommendation),
        "payload": _build_payload(recommendation, wo_type),
    }


def recommendations_to_work_orders(recs: list, *, field_id: str, tenant_id: str) -> list[dict]:
    """يحوّل قائمة توصيات إلى قائمة أوامر عمل، مُسقِطاً ما تعذّر استنتاج نوعه (`None`)."""
    work_orders: list[dict] = []
    for rec in recs:
        wo = recommendation_to_work_order(rec, field_id=field_id, tenant_id=tenant_id)
        if wo is not None:
            work_orders.append(wo)
    return work_orders


# ── G3 (F-D06): أمر عمل ⇐ مهمّة حقل ─────────────────────────────────────────────────
# أوامر العمل التي ما زالت قبل التنفيذ هي وحدها ما يُشتقّ منه مهمّة: المنجَز/المُتحقَّق/الملغى
# لا يُعاد فتحه مهمّةً جديدة.
_TASKABLE_WO_STATUSES = frozenset({"planned", "assigned", "in_progress"})


def work_order_to_field_task(work_order: dict) -> dict | None:
    """مسوّدة صفّ ``field_tasks`` من أمر عمل، أو ``None`` إن كان أمر العمل مغلقاً.

    تنقل الحقل والنوع فقط وتُعلن مصدرها (``source_event_type``/``source_agent``)؛ لا تخترع
    أولويّةً ولا موعداً ولا ملاحظةً زراعيّة — الباقي قيم الجدول الافتراضيّة. الرابط بين
    الطرفين يُحفَظ في أمر العمل (``payload.field_task_id``) لا هنا. نقيّة: لا I/O.
    """
    if work_order.get("status") not in _TASKABLE_WO_STATUSES:
        return None
    return {
        "field_id": work_order["field_id"],
        "task_type": work_order["wo_type"],
        "status": "pending",
        "source_event_type": "WORK_ORDER_CREATED",
        "source_agent": "work-order",
    }


# ── G3 (F-D09): إغلاق المهمّة ⇐ نتيجة منسوبة (لا تحقّق) ─────────────────────────────
#: النتائج الصريحة المقبولة عند الإغلاق — تصنيفٌ لِما أبلغ به المنفّذ، لا حكمٌ زراعيّ.
OUTCOME_RESULTS: frozenset[str] = frozenset(
    {"achieved", "partially_achieved", "not_achieved", "inconclusive"}
)


def build_work_order_outcome(
    work_order: dict,
    *,
    task_id: str,
    result: str | None,
    evidence_ref: str | None,
    recorded_by: str,
) -> dict | None:
    """سجلّ نتيجة منسوب إلى التوصية والقرار، أو ``None`` حين لا نتيجة صريحة بدليلها.

    الإغلاق الإداريّ (بلا ``result`` أو بلا ``evidence_ref``) ليس تحقّقاً زراعيّاً فلا يُنتج
    سجلّاً. السجلّ المُنتَج ``verified=False`` دائماً: هو ما أبلغ به المنفّذ مع مرجع دليله،
    والتحقّق خطوةُ إنسانٍ لاحقة لا يدّعيها الإغلاق. نقيّة: لا I/O.
    """
    if result not in OUTCOME_RESULTS:
        return None
    evidence = (evidence_ref or "").strip()
    if not evidence:
        return None
    payload = work_order.get("payload") or {}
    return {
        "result": result,
        "evidence_ref": evidence,
        "task_id": str(task_id),
        "recommendation_id": work_order.get("recommendation_id"),
        "decision_id": payload.get("decision_id"),
        "recorded_by": str(recorded_by),
        "source": "task_close",
        "verified": False,
    }
