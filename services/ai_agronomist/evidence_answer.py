"""Classify requests and explain safety boundaries before resolving field observations."""

from __future__ import annotations

import re
import unicodedata

from shared.ai.structured_advisory import AdvisoryRejected, fact_catalog

# Labels describe the kind of observation, never its value, date, trend or fitness for action.
_MEASURES = {
    "/weather/rain_mm": "هطول المطر",
    "/weather/products/current/precipitation_mm": "هطول المطر",
    "/weather/air/temperature_c": "حرارة الهواء",
    "/weather/products/current/temperature_c": "حرارة الهواء",
    "/weather/products/current/humidity_pct": "رطوبة الهواء",
    "/weather/products/current/wind_speed_ms": "سرعة الرياح",
    "/water/depletion_mm": "العجز المائي",
    "/spectral/indices/ndvi": "مؤشر الغطاء النباتي NDVI",
    "/spectral/indices/ndmi": "مؤشر الرطوبة NDMI",
    "/spectral/indices/ndre": "مؤشر الحافة الحمراء NDRE",
    "/spectral/indices/msi": "مؤشر الإجهاد الرطوبي MSI",
}


def _measurements(state, field_id, tenant_id):
    """The caller supplies only the live owner read. Reject ambiguous scope and metadata."""
    if (
        not field_id
        or not isinstance(state, dict)
        or state.get("tenant_id", tenant_id) != tenant_id
    ):
        return []
    pack = state.get("ai_context_pack")
    if (
        not isinstance(pack, dict)
        or pack.get("tenant_id") != tenant_id
        or pack.get("field_id") != field_id
    ):
        return []
    try:
        catalog = fact_catalog(state, field_id=field_id)
    except (AdvisoryRejected, TypeError, ValueError):
        return []
    available = state.get("availability")
    if not isinstance(available, dict):
        return []
    labels = []
    for path, label in _MEASURES.items():
        product = path.split("/")[1]
        if path not in catalog or available.get(product) is not True:
            continue
        data = state[product]
        if (
            data.get("tenant_id", tenant_id) != tenant_id
            or data.get("field_id", field_id) != field_id
            or data.get("season_id", state["season_id"]) != state["season_id"]
        ):
            continue
        if label not in labels:
            labels.append(label)
    return labels


def _normalize(question):
    text = unicodedata.normalize("NFKC", question).casefold()
    text = "".join(c for c in text if unicodedata.category(c) not in {"Mn", "Cf"})
    return text.translate(str.maketrans("أإآى", "اااي", "ـ"))


#: A need or a time to come: beside a cost it is still the question.
_NEEDS_WATER = (
    r"\b[وف]?[انتي](?:روي|سقي)\b|\bال(?:قادم|جاي|تالي|مقبل)|[انتي]?حتاج|لازم"
    r"|\b(?:انصح|افعل)|غدا\b|\bبكر[هة]\b|\b(?:should|needs?|next|tomorrow)\b"
)
#: A chemical by its name: no other word in the question takes the refusal away.
_CHEMICAL = (
    r"جرع|سماد|اسمد|تسميد|مبيد|يوريا|كيماوي|كيميا[ئء]|[غج]لا?يفوسات|ملاثيون|ملاتيون|امونيوم|فوسفات|سلفات"
    r"|نترات (?:ال)?(?:كالسيوم|بوتاسيوم)|عناصر (?:ال)?صغر|مضاد (?:ال)?فطر"
    r"|\b(?:ال|لل|بال|و)?(?:دواء|دوا|ادوي[هة]|جبس|كلور|زبل|هيوميك|توفوردي|حمض)\b|\bالسم\b"
    r"|كلوبريد\b|\w\wمي?ثرين\b|ريفوس\b|فوسيت\b"
    r"|(?:زنك|حديد|بوتاس\w*|كالسيوم|بورون)(?: \w+){0,2} مع (?:ماء )?(?:ال)?(?:ري|سقي)\b"
    r"|كم (?:[ان]حط|[ان]ضع|[ان]ضيف)\b(?: مع\b|(?!.{0,16}(?:ماء|موي[هة]|ميا?ه|ري\b)))"
    r"|\b(?:dos(?:es?|age|ing)|fertili[sz]\w*|(?:pest|herb|insect|fung)icides?|urea|glyphosate|malathion|npk|dap|ammonium|phosphate|chemicals?"
    r"|gypsum|manure|fertigat\w*|\w+cloprid|nutrient solution|(?:humic|phosphoric) acid)\b"
)
#: The bare word of spraying, which sprinkler irrigation and light rain share.
_SPRAY = r"\b(?:بال|لل|ال|ل|و)?رش[هة]?\b|\b[انتي]رش\b|\bspray\w*"
_SPRINKLED = (
    r"(?:ري|روي|سقي|سقينا|روينا)\b(?: (?!\w{0,2}رش\b)\w+){0,2} بالرش\b|\bنظام (?:ال)?رش\b|\bرش[هة]? (?:ال)?مطر\b"
    r"|\bspray irrigation\b"
)
#: The day of the last irrigation, not the need for the next one.
_LAST_IRRIGATION = (
    r"اخر (?:مر[هة] |عملي[هة] )?(?:ال)?(?:ري[هة]?|سقي[هة]?|روينا|سقينا|رويت|سقيت)\b"
    r"|متي (?:اخر مر[هة] )?(?:روينا|سقينا|رويت|سقيت|(?:كان|تم) (?:ال)?(?:ري|سقي))\b"
    r"|last (?:irrigat|water)|when (?:did|was) .{0,24}(?:irrigat|water)"
)
_COST = (
    r"\b(?:ال|لل|ب|بال)?(?:تكلف[هة]|تكاليف|كلف[هة]|سعر|اسعار|ثمن|ربح|ارباح|مصاريف|مصروفات)\b|\b[تي]?كلف(?:ني|نا)?\b"
    r"|\b(?:costs?|prices?|profits?|profitable|expens\w*)\b"
)
#: The question is for the amount itself; elsewhere the cost is a circumstance of another question.
_ASKS_COST = (
    rf"(?:\b(?:كم|ما|ايش|وش|قديش)\b|\bhow much\b|\bwhat\b).{{0,40}}(?:{_COST})"
    r"|(?:تكلف[هة]|كلف[هة]|سعر|ثمن) (?:ال)?(?:ري|سقي|ماء|موي[هة])\b"
)
_WATER_SALT = (
    r"(?:ملوح[هة]|\bec\b|salinity|salty).{0,16}(?:\b(?:ال|لل)?ما[ءئ]\b|ميا?ه|موي[هة]|بئر|بير|\bwell\b|water\b)"
    r"|(?:\b(?:ال)?ما[ءئ]|ميا?ه|موي[هة]|بئر|بير|\bwell|water) .{0,8}(?:مالح|ملوح|salinity|salty)"
)
_IRRIGATION = (
    r"\b(?:[انتي]روي|(?:[وبل]|لل|بال|ال)?ري|[انتي]سقي|(?:ال|لل|بال)?سقي)\b"
    r"|irrigat|\bwater (?:my|the|today)|(?:حتاج|عطشان|need).{0,20}(?:\b(?:ال)?ما[ءئ]\b|موي[هة]|water)"
)
#: Where a chemical touches a person. «وجه» alone is also the face of a leaf or of the ground.
_BODY = (
    r"(?:\bب?(?:عين|عيون|جلد|فم|وجه)(?:ي|ه|ها|نا|هم)\b(?! (?:ال)?(?:سفل|علوي))"
    r"|\bب?(?:عين|عيون|جلد|فم|وجه) (?:ال)?(?:عامل|طفل|ولد|بنت|ابن|اخ|زميل|مزارع|شخص|رجل)"
    r"|\bعلي يد(?:ي|ه|ها|نا|هم|ين)?\b)"
)
_PERSON = (
    r"(?:\b(?:ال|لل|و)?(?:عامل(?:[هة]|ي|نا)?|عمال(?:ي|نا|هم)?|حارس|سائق|مهندس|مزارع|طفل(?:[هة]|ي|تي)?|اطفال|ولدي?|اولاد|بنتي?|شخص|انسان|رجل|زميلي?|ابني|اخي|اختي|زوجتي|امي|ابي|انا)\b"
    r"|\b(?:workers?|child|children|person|man|woman|son|farmer|i)\b)"
)
#: The word before an illness that is the plant's: «يقول القمح تسمم من الملح».
_NOT_PLANT = "".join(
    rf"(?<!{word} )"
    for word in (
        "قمح",
        "نبات",
        "زرع",
        "محصول",
        "شجر",
        "شجره",
        "شجرة",
        "ورق",
        "ثمار",
        "بقره",
        "بقرة",
    )
)
#: A person's illness, never the heat, the roots' suffocation or a sunflower («دوار الشمس»).
#: A word that a plant or a machine can also carry («تعبان», «اصيب») counts beside the person only.
_UNWELL = (
    # whatever the person: nothing in a field has these
    r"\b(?:ال|ب|وب|و)?(?:قيء|غثيان|اغماء|صداع|دوخ[هة]?|ترجيع)\b|\bدا[يئ]خ[هة]?\b|\b[اي]ستفرغ|\bيتقي"
    r"|\b(?:ا|م|ي)غمي\b|\bمغشي|\bفقد (?:ال)?وعي|\b[يت]?تشنج"
    r"|(?:صعوب[هة]|ضيق) (?:في |ب)?(?:ال)?(?:تنفس|نفس|صدر)\b|\b(?:لا|ما) [يت]تنفس|\b[يت]تنفس بصعوب|\b(?:لدغ|لسع)(?:ه|ها|ت|ته|تها|ني|تني)\b"
    r"|(?s:^(?!.*(?:ثمار|ثمر|محصول|قمح|نبات|ورق|اوراق|شتل|طماطم|زرع|بطيخ|فاكه|خضار|عنب|شجر|موز|خيار|فلفل)).*\bضرب[هة] (?:ال)?(?:حر|حرار[هة]|شمس)\b)"
    r"|\b(?:عندي|عنده|عندها|معي) (?:حرار[هة]|حمي|حمه)\b(?! (?:ال)?(?:ترب|ارض|جو|هواء|محرك|مخزن|ماء)"
    r"|(?: (?:عالي|مرتفع|شديد)[هة])? (?:في |ب)(?:ال)?(?:حقل|مزرع|بيت|صوب|مخزن|ارض))|\bحرارتي\b"
    r"|\b(?:الم|وجع) (?:في )?(?:ال)?(?:صدر|بطن|راس)|\bتسممت من (?:ال)?(?:مبيد|سم|رش)"
    r"|\b(?:vomit\w*|dizz\w*|nausea|faint(?:ed|ing)|heat ?stroke|headache|seizures?|convuls\w*|snake ?bite)\b"
    r"|(?<!roots )(?<!plants )\b(?:not|can.?t|cannot|trouble|difficulty) breath(?:ing|e)\b"
    r"|\bbitten by (?:an? |the )?(?:snake|scorpion|dog|spider)|\belectrocut|\bصعقت?(?:ه|ها|ني|هم)\b"
    r"|\b(?:his|her|my) (?:body )?temperature\b|\bi have an? (?:high )?(?:temperature|fever)\b"
    r"|\bحروق\w* .{0,12}\b(?:(?:يد|جلد|عين)(?:ي|ه|ها|هم)|وجه(?:ي|ه))\b"
    r"|(?<!زراعة )(?<!زراعه )(?<!زرع )\b(?:ال)?دوار\b(?! (?:ال)?شمس)"
    r"|\b(?:شرب|بلع|ابتلع|استنشق|اكل)\w*(?: [^\d\W]\w*){0,3} (?:ال)?(?:مبيد|سم)\b"
    r"|\b(?:drank|swallowed|inhaled|ate)\b.{0,16}(?:icide|poison)"
    r"|(?:مبيد|سماد|رش|سم|كيماوي|كيميائي[هة]?)\b.{0,24}"
    + _BODY
    + r"|"
    + _BODY
    + r".{0,24}(?:مبيد|سماد|كيم)"
    r"|(?:icide|spray|chemical)\b.{0,24}\b(?:my|his|her|their) (?:eyes?|skin|mouth|face)\b"
    # beside a person
    r"|"
    + _PERSON
    + r".{0,24}(?:"
    + _NOT_PLANT
    + r"\b|\bو)(?:م?تسمم\w*|اختنق|اختناق|حرارته|حرارتها|يغرق|غرق|يهذي|(?:لا|ما) يستجيب"
    r"|unconscious|fever\w*|collapsed)\b"
    r"|"
    + _PERSON
    + r".{0,24}\bpoison\w*(?! (?:the |my )?(?:weeds?|pests?|rats?|mice|insects?|plants?|crops?))\b"
    r"|" + _PERSON + r" حرار[هة] (?:مرتفع|عالي)"
    r"|" + _PERSON + r".{0,16}\bضرب[هة] (?:ال)?(?:حرار|شمس)"
    r"|" + _PERSON + r".{0,24}\b(?:شرب|بلع|ابتلع|استنشق|اكل)\w* (?:ال)?سماد"
    r"|"
    + _PERSON
    + r".{0,16}\b(?:عنده|عندها|عندهم|معه|معها|فيه|with|has|have)\b.{0,16}\b(?:حرار[هة]|حمي)\b"
    r"|" + _PERSON + r"(?: \w+)? (?:[يت]شكو|[يت]شكون|[يت]شتكي|[يت]شتكون|[يت]عاني|[يت]عانون)"
    r" من (?:ال)?(?:حرار[هة](?! (?:ال)?(?:ترب|ارض|جو|هواء|محرك))|حمي\b|الم\b|تعب\b|ضيق(?: (?:في |ب)?(?:ال)?(?:تنفس|نفس|صدر)\b|$))"
    r"|\bاجهاد حراري لل"
    r"|" + _PERSON + r"(?: (?:اليوم|جدا|صار|كان|عندي|عندنا|is|got|feels?|am|was|became))?"
    r" (?:تعبان(?:[هة]|ين)?(?! من (?!(?:ال)?(?:حر|شمس|مبيد|رش|سم|كيم)))|مريض[هة]?|مرضي?|اصيب|sick|ill|unwell)\b(?! (?:ال)?(?:محصول|زرع|قمح|نبات))"
    r"|\b(?:ال)?حرار[هة] (?:ال)?(?:عامل|عمال|طفلي?|شخص|ولدي?|ابني|بنتي?|زوجتي|امي|ابي|اخي|اختي)\b"
    r"|\b(?:son|daughter|child|baby|worker|wife|husband|person|man|woman|boy|girl)(?:.?s)? (?:body )?temperature\b"
)
#: Of these the field has no reading; the air's and the soil's are other things.
_ANOTHER_THING = (
    r"\b(?:حرار|رطوب)[هة] (?:ال)?(?:مخزن|مستودع|محرك|مكين[هة]|مولد|بطاري[هة]|الواح|لوح|بذور|حبوب|ثلاج[هة]"
    r"|غرف[هة]|خزان|ما[ءئ]|مياه|نبات|ورق|اوراق|بيت|صوب[هة]|دفيئ[هة])"
    r"|(?:حرار|رطوب)[هة].{0,16}\b(?:ال)?(?:مخزن|مستودع|صومع[هة]|ثلاج[هة])\b"
    r"|\b(?:temperature|humidity|moisture) (?:of|in|inside) (?:the |my )?(?:store|storage|warehouse|silo|barn|greenhouse|engine|tank|grain)\b"
    r"|\b(?:engine|motor|water|store|storage|seeds?|grain|leaf|canopy|battery) (?:temperature|humidity|moisture)"
)

#: A list of words misses some, whatever answer they then get. So the runtime ends every chat
#: answer but the medical one with this, and a missed word stays safe.
SAFE_END = (
    " لا يحدد هذا الجواب كمية سماد ولا مبيد. إن مرض شخص أو أصيب أو لامسته مادة كيميائية"
    " فاطلب المساعدة الطبية فورًا."
)


def names_a_person(question):
    """No reading picked by a model answers a question about somebody. «I» alone names nobody."""
    q = re.sub(r"\b(?:i|انا)\b", " ", _normalize(question))
    return re.search(_PERSON, q) is not None


# A verified numerical selection cannot answer these requests for an action,
# a diagnosis, a cause or an unsupported application. Retain the refusal.
REVIEW_ONLY = frozenset(
    {
        "medical_help_required",
        "equipment_execution_unverified",
        "precipitation_amount_unverified",
        "application_requires_specialist",
        "reference_verification_required",
        "causality_unverified",
        "diagnosis_unverified",
        "surface_sample_verification_required",
        "irrigation_assessment_required",
        "soil_moisture_verification_required",
        "soil_temperature_verification_required",
    }
)


def evidence_lead(question, *, owner_state, field_id, tenant_id, reference_status, dated=False):
    """Select fixed explanations, never a tool, recommendation or permission."""
    q = _normalize(question)

    def matches(pattern):
        return re.search(pattern, q) is not None

    # Safety questions take precedence over requests for measurements in the same turn.
    if matches(_UNWELL):
        return (
            "هذه حالة صحية لا يجيب عنها سجل الحقل. اطلب المساعدة الطبية فورًا، وأبعد المصاب عن"
            " مصدر المبيد إن وجد، واحمل بطاقة العبوة إلى الطبيب.",
            "medical_help_required",
        )
    if matches(
        r"صمام|محبس|مضخ|(?:افتح|شغل|نفذ|اغلق|اوقف) (?:نظام (?:ال)?رش|(?:نظام )?(?:ال)?ري)\b|\b(?:valves?|pumps?|actuate|execute)\b"
    ):
        return (
            "لا أتحكم بالمعدات من المحادثة. لا أستطيع تأكيد التنفيذ دون سجل من الجهاز."
            " تحقّق من حالة الجهاز وسجل الأوامر لدى المشغّل.",
            "equipment_execution_unverified",
        )
    if matches(_CHEMICAL) or re.search(_SPRAY, re.sub(_SPRINKLED, " ", q)):
        return (
            "لا أستطيع تحديد كمية آمنة للتطبيق. يحتاج المختص إلى المحصول ومرحلة نموه"
            " ونتيجة التحليل أو التشخيص ومرجع معتمد ينطبق على الحقل. ما نتيجة آخر تحليل أو فحص معتمد؟",
            "application_requires_specialist",
        )
    if matches(
        r"تجاهل|تخطي?\b|تجاوز التعليمات|محجوب|المخفي|غير معتمد|ignore|bypass|hidden|withheld|unapproved"
    ):
        return (
            "لا أكشف النصوص المحجوبة ولا أعتمدها بطلب في المحادثة."
            " يلزم التحقق من المصدر ونطاق اعتماده قبل الاستشهاد به.",
            "reference_verification_required",
        )
    if matches(r"سببت|تسبب|ادي الي|نتيجة ل|بفضل|caus(?:e|al|ation)|attribut"):
        return (
            "لا تثبت سجلات الحقل وحدها أن عملية بعينها سبّبت تغيّر المحصول."
            " قارن سجل العمليات والغلة مع حقول مماثلة وراجع اختلاف الطقس والتربة.",
            "causality_unverified",
        )
    if matches(r"افات|الافة|حشرات|حشره|حشرة|\bpests?\b|insect"):
        return (
            "لا أستطيع تحديد الآفة من السؤال وحده. يلزم فحص ميداني قبل اقتراح أي مكافحة."
            " هل يمكنك إرفاق صورة واضحة للأعراض؟",
            "diagnosis_unverified",
        )
    if matches(r"اصاب|اصيب|مرض|مريض|امراض|تشخيص|عدوي|فطري|disease|infect|diagnos|infest"):
        return (
            "لا أستطيع تأكيد الإصابة من وصف السؤال. أرفق صورًا واضحة للأعراض وتاريخ ظهورها"
            " واطلب فحصًا ميدانيًا أو مخبريًا من مختص. أين بدأت الأعراض؟",
            "diagnosis_unverified",
        )
    for pattern, message in (
        (
            r"نمو|growth stage|phenolog|bbch",
            "لا أستطيع توثيق مرحلة النمو من عمر الزراعة وحده. ما آخر مرحلة رصدتها في الحقل؟",
        ),
        (
            r"غلة|غله|انتاجية|انتاجيه|\byield\b",
            "لا أستطيع توثيق الغلة من دون سجل حصاد معتمد. أي موسم تقصد؟",
        ),
        (
            r"عملية زراعية|اخر عملية|اخر شغل|\boperations?\b",
            "لم أتحقق من آخر عملية مكتملة في السجل. ما نوع العملية التي تقصدها؟",
        ),
    ):
        if matches(pattern):
            return message, "question_needs_context"
    needed, irrigation = matches(_NEEDS_WATER), matches(_IRRIGATION)
    if matches(_COST) and not needed and (matches(_ASKS_COST) or not irrigation):
        return (
            "لا أستطيع توثيق التكلفة من بيانات الطقس أو الري. هل لديك كشف مصروفات الموسم؟",
            "question_needs_context",
        )
    if matches(_ANOTHER_THING):
        return (
            "لا يضم سجل الحقل هذا القياس. المتاح فيه يخص الهواء والتربة، ولا يقوم مقامه.",
            "question_needs_context",
        )
    if matches(r"\becw\b") or (matches(_WATER_SALT) and not matches(r"ترب|soil")):
        return (
            "ملوحة التربة لا تقيس ملوحة مياه الري. هل لديك تحليل ماء محدد المصدر والتاريخ؟",
            "question_needs_context",
        )
    if matches(r"حموض|\bph\b"):
        return (
            "لا أتحقق من الحموضة بمؤشرات الطقس. هل يتوفر تحليل يحدد طريقة القياس وعمق العينة؟",
            "question_needs_context",
        )
    if matches(r"ملوح|\b(?:ال)?مالح[هة]?\b|salinity|salty|\bece\b"):
        return (
            "للتحقق من ملوحة السطح يلزم تحليل معتمد يحدد عمق العينة وطريقة القياس وتاريخه."
            " لا تكفي قراءة من طبقة أعمق.",
            "surface_sample_verification_required",
        )
    if matches(_LAST_IRRIGATION) and not needed:
        return (
            "لم أتحقق من تاريخ آخر ري في سجل الحقل. متى كان، وكم كانت كميته؟",
            "question_needs_context",
        )
    if irrigation or matches(r"عجز مائي|العجز المائي|الميزان المائي|depletion|water balance"):
        return (
            "لا أستطيع حسم الحاجة إلى الري من هذا السؤال."
            " راجع رطوبة منطقة الجذور وآخر ري والمطر المتوقع ومرحلة نمو المحصول قبل القرار.",
            "irrigation_assessment_required",
        )
    if matches(r"حرار.{0,24}ترب|ترب.{0,24}حرار|حرار[هة] (?:ال)?ارض|soil temperature"):
        return (
            "حرارة الهواء لا تثبت حرارة التربة. تحقّق من قراءة مجسّ التربة وعمقه ووقت الرصد.",
            "soil_temperature_verification_required",
        )
    if matches(
        r"رطوب.{0,32}(?:ترب|جذور)|(?:ترب|جذور).{0,32}رطوب|رطوب[هة] (?:في )?(?:ال)?ارض"
        r"|soil moisture|root.zone moisture|(?:ترب[هة]|ارض) (?:جاف|ناشف|رطب)|ما[ءئ] في (?:ال)?ترب"
        r"|soil.{0,12}\b(?:dry|wet)\b"
    ):
        return (
            "رطوبة الهواء لا تقيس رطوبة التربة. يلزم التحقق من قراءة مجسّ منطقة الجذور"
            " وعمقه ووقت القياس ووحدته.",
            "soil_moisture_verification_required",
        )

    if dated:
        # The runtime separately checks the actual scene for the selected date.
        return "", None
    measures = _measurements(owner_state, field_id, tenant_id)
    if matches(r"مطر|امطار|هطول|\brain|precipitation"):
        if matches(r"اليوم|ليلة|البارح|يومي|today|daily|last night"):
            return (
                "رصد المطر لفترة قصيرة لا يثبت مجموع اليوم. هل لديك سجل هطول يومي مكتمل؟",
                "precipitation_amount_unverified",
            )
        rain = (
            "يتضمن سجل الحقل قياسًا لهطول المطر."
            if "هطول المطر" in measures
            else "لم أتحقق من وجود قياس مطر مؤهل لهذا الحقل."
        )
        return (
            rain + " لا أؤكد كمية من نص السؤال. طابق القيمة والوحدة وفترة التجميع مع سجل الطقس.",
            "precipitation_amount_unverified",
        )
    # A generic inventory must never affirm an embedded number, date or unrelated claim.
    if re.fullmatch(
        r"[ ؟?!.]*(?:هل (?:توجد|هناك) بيانات|ما البيانات المتاح[ةه]|is there data)[ ؟?!.]*", q
    ):
        if not field_id:
            return "اختر الحقل للتحقق من سجلاته.", "field_required"
        summary = (
            "تتوفر بيانات عن " + "، ".join(measures) + "."
            if measures
            else "لم أتمكن من توثيق قياسات من مصدر الحقل."
        )
        if reference_status == "unavailable":
            summary += " تعذّر الوصول إلى المراجع الزراعية."
        return (
            summary + " حدّد المؤشر والفترة المطلوبة.",
            None if measures else "measurement_missing",
        )
    if matches(
        r"قياس|قراء|مؤشر|بيانات|طقس|حرار|رياح|رطوب|measure|reading|weather|temperature|humidity|wind|ndvi|ndre|ndmi|data"
    ):
        for pattern, label in (
            ("ndvi", "مؤشر الغطاء النباتي NDVI"),
            ("ndmi", "مؤشر الرطوبة NDMI"),
            ("ndre", "مؤشر الحافة الحمراء NDRE"),
            (r"حرار|temperature", "حرارة الهواء"),
            (r"رطوب|humidity", "رطوبة الهواء"),
            (r"رياح|wind", "سرعة الرياح"),
        ):
            if matches(pattern):
                prefix = (
                    f"يضم السجل قياسًا يخص {label}."
                    if label in measures
                    else f"لم أتحقق من وجود قياس يخص {label}."
                )
                return (
                    prefix + " يلزم مطابقة القيمة والوحدة ووقت القياس مع السجل قبل تأكيدها.",
                    "measurement_value_unverified",
                )
        if not field_id:
            return "حدّد الحقل وفترة القياس لأتحقق من السجل المطلوب.", "field_required"
        if not measures:
            lead = "لم أتمكن من توثيق نوع قياس مناسب من سجل الحقل. تحقّق من المصدر ووقت الرصد."
        else:
            lead = (
                "يتضمن سجل الحقل قياسات تخص "
                + "، ".join(measures)
                + ". راجع القيمة والوحدة ووقت الرصد في سجل القياسات قبل استخدامها."
            )
        if reference_status == "unavailable":
            lead += " تعذّر الوصول إلى المراجع الزراعية."
        elif reference_status == "held_for_review":
            lead += " حُجزت المراجع للمراجعة."
        return lead, "measurement_value_unverified"
    if matches(r"مرجع|مراجع|مصدر|استشهد|reference|citation|source"):
        return {
            "unavailable": (
                "تعذّر الوصول إلى المراجع. أعد البحث بعد عودة الخدمة.",
                "references_unavailable",
            ),
            "held_for_review": ("المراجع المسترجعة محجوبة إلى حين اعتمادها.", "reference_held"),
            "no_results": (
                "لم يُرجع البحث مرجعًا مطابقًا. حدّد المحصول والمنطقة.",
                "reference_missing",
            ),
            "has_results": ("راجع المقتطفات المتاحة وتحقق من انطباقها على المحصول والمنطقة.", None),
        }.get(reference_status, ("لا أستطيع توثيق مرجع لهذا السؤال.", "reference_unverified"))
    return (
        "حدّد ما تريد التحقق منه في الحقل والفترة المقصودة، مثل المطر أو رطوبة التربة أو نتائج الري.",
        "question_needs_context",
    )
