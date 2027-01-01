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
    "scouting": frozenset({"فحص", "افحص", "إفحص", "استكشاف", "كشف", "معاينة", "تفقد"}),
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
_CHEMICAL_EN = (
    "spray",
    "pesticid",
    "fungicid",
    "insecticid",
    "herbicid",
    "fertili",
    "fertigat",
    "acaricid",
    "chemical",
)

# أدوات النفي/التحذير: نصٌّ منفيّ لا يُنتج نوع إجراء أبداً («تجنّب الري عند توقع أمطار»).
_NEGATION_AR = frozenset(
    {
        "ألا",
        "الا",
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
        "محظور",
        "غير",
        "إلغاء",
        "الغاء",
        "بلا",
        "أجل",
        "اجل",
        "ألغ",
        "الغ",
        "ألغى",
        "الغى",
        "مؤجل",
        "موجل",
        "تأخير",
        "تاخير",
        "وقف",
        "انتظر",
        "مو",
        "مش",
        "لم",
    }
)
# Colloquial Arabic uses «ما ترش» / «وما ترش» for a chemical prohibition.
# «ما» also introduces questions; only recognize it next to a complete action verb,
# never as a global negation token (e.g. «ما مدة الانتظار؟»).
_DIALECT_NEGATED_CHEMICAL_VERBS = frozenset(
    {
        "ترش",
        "يرش",
        "نرش",
        "أرش",
        "ارش",
        "ترشوا",
        "ترشون",
        "يرشوا",
        "يرشون",
        "تسمد",
        "يسمد",
        "نسمد",
        "أسمد",
        "اسمد",
        "تسمدوا",
        "تسمدون",
        "يسمدوا",
        "يسمدون",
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
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "unnecessary",
        "can't",
        "cannot",
        "cant",
        "mustn't",
        "shouldn't",
        "needn't",
        "defer",
        "deferred",
        "postponed",
        "cancelled",
        "canceled",
        "prohibited",
        "forbidden",
        "banned",
        "disallowed",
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
    for i, token in enumerate(tokens):
        if token in _NEGATION_EN:
            return True
        # Arabic conjunctions can attach directly to negation (ولا، فلا، وتجنب).
        # Strip only one of these two prefixes, then match the full negation token.
        forms = (token, token[1:]) if token.startswith(("و", "ف")) else (token,)
        if any(form in _NEGATION_AR or form.startswith("تجنب") for form in forms):
            return True
        if any(
            form.startswith("لا") and form[2:] in _DIALECT_NEGATED_CHEMICAL_VERBS | {"رش", "تسميد"}
            for form in forms
        ):
            return True
        if (
            "ما" in forms
            and i + 1 < len(tokens)
            and tokens[i + 1] in (_DIALECT_NEGATED_CHEMICAL_VERBS | {"يحتاج", "نحتاج", "تحتاج"})
        ):
            return True
    return False


def _mentions_chemical(tokens: list[str]) -> bool:
    return any(
        t.startswith(_CHEMICAL_EN)
        or _ar_forms(t) & (_CHEMICAL_AR | _DIALECT_NEGATED_CHEMICAL_VERBS)
        or any(
            form.startswith("لا") and form[2:] in _DIALECT_NEGATED_CHEMICAL_VERBS | {"رش", "تسميد"}
            for form in _ar_forms(t)
        )
        for t in tokens
    )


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


# Classify action verbs separately from materials (spraying foliar fertilizer is
# a spraying action, not a second fertilizer-application instruction).
_SPRAY_VERBS_AR = frozenset(
    {"رش", "ترش", "يرش", "نرش", "أرش", "ارش", "ترشوا", "ترشون", "يرشوا", "يرشون", "مكافحة"}
)
_FERT_VERBS_AR = frozenset(
    {"تسميد", "تسمد", "يسمد", "نسمد", "أسمد", "اسمد", "تسمدوا", "تسمدون", "يسمدوا", "يسمدون"}
)


def _chemical_positions(tokens: list[str], wo_type: str) -> list[int]:
    en, ar = (_SPRAY_EN, _SPRAY_AR) if wo_type == "spraying" else (_FERT_EN, _FERT_AR)
    return [i for i, t in enumerate(tokens) if t.startswith(en) or _ar_forms(t) & ar]


def _chemical_action_positions(tokens: list[str], wo_type: str) -> list[int]:
    ar = _SPRAY_VERBS_AR if wo_type == "spraying" else _FERT_VERBS_AR
    en = ("spray",) if wo_type == "spraying" else ("fertiliz", "fertilis", "fertigat")
    positions = [
        i
        for i, token in enumerate(tokens)
        if _ar_forms(token) & ar
        or (
            token.startswith(en)
            and token
            not in {"fertilizer", "fertilizers", "fertiliser", "fertilisers", "sprayer", "sprayers"}
        )
    ]
    # "apply fertilizer" is an action; a bare material name is not.
    material = _chemical_positions(tokens, wo_type)
    if not positions:
        positions = [i for i, token in enumerate(tokens) if token == "apply" and i + 1 in material]
    return positions


def _chemical_warning(tokens: list[str]) -> bool:
    return any(
        _ar_forms(token) & {"تحذير", "تنبيه", "خطر", "خطير", "خطرة"}
        or token in {"warning", "caution", "unsafe", "danger", "dangerous", "hazardous", "risky"}
        for token in tokens
    )


def _chemical_deferral(tokens: list[str]) -> bool:
    return any(_ar_forms(token) & {"لاحق", "لاحقا"} or token == "later" for token in tokens)


def _nonaffirmative_chemical_clause(text: str, wo_type: str) -> bool:
    """Recognize bounded non-orders without mistaking a separate question for one.

    In chemical context, deferral, danger, lack of need, temporal fragments and
    questions are not affirmative stored intent. Preserve punctuation until this
    check: the token classifier alone cannot distinguish «ترش؟» from «ترش».
    This is deliberately a refusal rule, not a general Arabic/English parser.
    """
    lowered = text.lower()
    if _chemical_warning(_tokens(lowered)):
        return True
    # A detached deferral ("Spray. Later.") still qualifies the previous action.
    # Delaying a separately named nonchemical operation does not.
    pending_action = False
    for sentence in re.split(r"[.!?؟\n]+", lowered):
        tokens = _tokens(sentence)
        if not tokens:
            continue
        pending_action = bool(_chemical_action_positions(tokens, wo_type)) or (
            pending_action and not any(_keyword_type([token]) for token in tokens)
        )
        if pending_action and _chemical_deferral(tokens):
            return True
    clauses = re.split(r"([,،;؛.!?؟\n]+)", lowered)
    for i in range(0, len(clauses), 2):
        clause = _tokens(clauses[i])
        actions = _chemical_action_positions(clause, wo_type)
        if not actions:
            continue
        forms = [_ar_forms(token) for token in clause]
        first = actions[0]
        punctuation = clauses[i + 1] if i + 1 < len(clauses) else ""
        if "?" in punctuation or "؟" in punctuation:
            return True
        if first > 0 and clause[first - 1] in {"بعد", "قبل", "after", "before"}:
            return True
        if any(
            form & {"هل", "متى", "كيف", "اين", "أين", "لماذا", "ماذا", "ما", "كم"}
            or token in {"when", "why", "how", "whether", "where", "what", "which"}
            for token, form in zip(clause[:first], forms[:first], strict=True)
        ):
            return True
        if any(
            clause[j]
            in {
                "do",
                "does",
                "did",
                "can",
                "could",
                "should",
                "shall",
                "may",
                "must",
                "would",
                "will",
            }
            and clause[j + 1] in {"i", "we", "you", "he", "she", "they"}
            for j in range(max(0, first - 1))
        ):
            return True
        if any(
            form & {"مافي", "مافيش", "مفيش", "مافيه"}
            and j + 1 < len(forms)
            and forms[j + 1] & {"داع", "داعي", "حاجة"}
            for j, form in enumerate(forms)
        ):
            return True
    return False


def _positive_chemical_text(text: str, wo_type: str, *, declared: bool = False) -> bool:
    if _nonaffirmative_chemical_clause(text, wo_type):
        return False
    tokens = _tokens(text.lower())
    positions = _chemical_action_positions(tokens, wo_type)
    other = "fertilization" if wo_type == "spraying" else "spraying"
    if not positions or _chemical_action_positions(tokens, other):
        return False
    # A material of the other family or an additional action is ambiguous absent
    # the stored explicit type. A dependent clause ("inspect before spraying")
    # does not authorize a chemical action; a clear explicit sequence can.
    nonchemical = [i for i, token in enumerate(tokens) if _keyword_type([token]) is not None]
    if not declared and (nonchemical or _chemical_positions(tokens, other)):
        return False
    first = positions[0]
    if any(i < first for i in nonchemical) and (
        not declared or tokens[first - 1] not in {"ثم", "then"}
    ):
        return False
    remaining = tokens[:]
    # Only bounded qualifiers *after* the affirmative action, with explicit stored
    # type, are not action negation. An unrecognized qualifier remains a refusal.
    if declared:
        for i in range(first + 1, len(tokens)):
            form = tokens[i][1:] if tokens[i].startswith(("و", "ف")) else tokens[i]
            tail = tokens[i:]
            if tuple(tail[:2]) in {("دون", "تأخير"), ("without", "delay")}:
                remaining[i : i + 2] = ["", ""]
            elif tuple(tail[:2]) == ("لا", "يتجاوز") and len(tail) > 2 and tail[2].isdecimal():
                remaining[i : i + 2] = ["", ""]
            elif tuple(tail[:3]) == ("لا", "يقل", "عن") and len(tail) > 3 and tail[3].isdecimal():
                remaining[i : i + 3] = [""] * 3
            elif (
                len(tail) > 3
                and tuple(tail[:3]) in {("no", "more", "than"), ("no", "less", "than")}
                and tail[3].isdecimal()
            ):
                remaining[i : i + 3] = [""] * 3
            elif (tokens[i] == "تجنب" or form == "تجنب") and (
                tuple(tail[1:2]) in {("الرياح",), ("الحر",)}
                or tuple(tail[1:3]) in {("ساعات", "الرياح"), ("ساعات", "الحر")}
            ):
                remaining[i] = ""
            elif tuple(tail[:3]) == ("avoid", "windy", "hours"):
                remaining[i] = ""
            elif tokens[i] == "غير" and tokens[i - 1] == "البقع" and tail[1:2] == ["المعالجة"]:
                remaining[i] = ""
    return not _is_negated(remaining)


def _nonchemical_primary_matches(text: str, wo_type: str) -> bool:
    # Punctuation separates clauses. A negative chemical clause can precede
    # an independently affirmative inspection, but no later contradiction or
    # second action can be hidden by returning after the first accepted clause.
    matched = False
    for clause in re.split(r"[,،;؛.!?]+", text.lower()):
        tokens = _tokens(clause)
        chemical = [i for i, token in enumerate(tokens) if _mentions_chemical([token])]
        nonchemical = [
            (i, found) for i, token in enumerate(tokens) if (found := _keyword_type([token]))
        ]
        if matched:
            if chemical or _is_negated(tokens) or any(found != wo_type for _, found in nonchemical):
                return False
            continue
        if chemical and (not nonchemical or chemical[0] < nonchemical[0][0]):
            if _is_negated(tokens) and not nonchemical:
                continue
            return False
        if not nonchemical:
            continue
        if nonchemical[0][1] != wo_type or _is_negated(tokens):
            return False
        if any(found != wo_type for _, found in nonchemical):
            return False
        if chemical:
            # Only a subordinate temporal reference, not an independently
            # executable secondary chemical action, may describe this work.
            first = chemical[0]
            if first == 0 or tokens[first - 1] not in {"بعد", "قبل", "after", "before"}:
                return False
            if any(token in {"ثم", "then", "and", "بعدها"} for token in tokens[first + 1 :]):
                return False
            actions = [
                index
                for kind in CHEMICAL_WO_TYPES
                for index in _chemical_action_positions(tokens, kind)
            ]
            if len(actions) > 1:
                return False
        matched = True
    return matched


def _nonchemical_type_matches(rec: dict, wo_type: str) -> bool:
    texts = [
        (value, _tokens(value.lower()))
        for key in ("action", "kind", "type", "category", "title")
        if isinstance((value := rec.get(key)), str) and value.strip()
    ]
    # Keep the existing nonchemical behavior when no chemical context needs
    # this exception. Otherwise every action-bearing field must agree: a safe
    # subordinate mention in a title cannot override a conflicting action field.
    if not any(_mentions_chemical(tokens) for _, tokens in texts):
        return True
    for value, tokens in texts:
        if _mentions_chemical(tokens):
            if not _nonchemical_primary_matches(value, wo_type):
                return False
        elif _is_negated(tokens) or any(
            found != wo_type for token in tokens if (found := _keyword_type([token]))
        ):
            return False
    return True


def stored_recommendation_authorizes(stored_rec, wo_type: str) -> bool:
    """A stored declaration or positive chemical intent, never a conflicting action."""
    if wo_type not in CHEMICAL_WO_TYPES or not isinstance(stored_rec, dict):
        return False
    declared, refusal = explicit_wo_type(stored_rec)
    if refusal is not None or declared is not None and declared != wo_type:
        return False
    texts = [
        value
        for key in ("action", "kind", "type", "category", "title")
        if isinstance((value := stored_rec.get(key)), str) and value.strip()
    ]
    # A known conflicting primary/action declaration cannot be overridden by a
    # title or the requested chemical type. Non-action text alone is not proof.
    for value in texts:
        tokens = _tokens(value.lower())
        if _mentions_chemical(tokens) or _chemical_positions(tokens, wo_type):
            if not _positive_chemical_text(value, wo_type, declared=declared == wo_type):
                return False
        # A separate warning or standalone deferral qualifies the stored action too.
        elif _chemical_warning(tokens) or _chemical_deferral(tokens):
            return False
        elif _is_negated(tokens) or any(_keyword_type([token]) is not None for token in tokens):
            return False
    return declared == wo_type or any(_positive_chemical_text(value, wo_type) for value in texts)


def classify_recommendation(rec: dict, requested: str | None = None) -> tuple[str | None, str]:
    """(نوع أمر العمل أو None، السبب). لا يخترع نوعاً ولا يستنتج نوعاً كيميائيّاً من نصّ.

    الأسباب: ``explicit`` · ``inferred`` · ``unknown_wo_type`` · ``negated`` ·
    ``chemical_requires_explicit_type`` · ``not_inferable`` · ``no_action_text``.
    """
    wo_type, refusal = explicit_wo_type(rec, requested)
    if refusal:
        return None, refusal
    text = _action_text(rec)
    tokens = _tokens(text)
    if wo_type is not None:
        if wo_type not in CHEMICAL_WO_TYPES and not _nonchemical_type_matches(rec, wo_type):
            return None, "chemical_requires_explicit_type"
        return wo_type, "explicit"
    if not text.strip():
        return None, "no_action_text"
    if _is_negated(tokens):
        return None, "negated"
    if _mentions_chemical(tokens):
        return None, "chemical_requires_explicit_type"
    # Structured nonchemical category disambiguates a secondary title action;
    # it never overrides negation or bypasses the chemical gate above.
    category = rec.get("category")
    if isinstance(category, str) and category.strip().lower() in {
        "irrigation",
        "scouting",
        "harvest",
    }:
        category = category.strip().lower()
        action = rec.get("action")
        if isinstance(action, str):
            primary = _keyword_type(_tokens(action.lower()))
            if primary is not None and primary != category:
                return None, "not_inferable"
        return category, "inferred"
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
