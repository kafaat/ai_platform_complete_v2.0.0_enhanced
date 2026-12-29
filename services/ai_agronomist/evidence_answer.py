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


EXPOSURE = "medical_help_required"
SAFE_END = (
    " لا يحدد هذا الجواب كمية سماد ولا مبيد. إن مرض شخص أو أصيب أو لامسته مادة كيميائية"
    " فاطلب المساعدة الطبية فورًا."
)
_APPLICATION = (
    "لا أستطيع تحديد كمية آمنة للتطبيق أو تأكيد الخلط. يحتاج المختص إلى ملصق المنتج"
    " والمحصول ومرحلة نموه ومرجع معتمد ينطبق على الحقل. ما نتيجة آخر تحليل أو فحص معتمد؟",
    "application_requires_specialist",
)
_EMERGENCY = (
    "اتصل بالطوارئ المحلية فورًا أو بمركز السموم عند الاشتباه بالتسمّم."
    " لا تنتظر ردّ المستشار الزراعي. لا أستطيع تشخيص الحالة أو وصف علاج.",
    EXPOSURE,
)
_PRODUCT = re.compile(
    r"مبيد|سماد|اسمد|تسميد|كيميا|كيماو|(?:ال)?سم\s+(?:ال)?(?:رش|حشر|فئران|زراع)"
    r"|يوريا|سوبر فوسفات|نترات (?:ال)?(?:امونيوم|كالسيوم|بوتاسيوم)|جلا?يفوس[اي]ت|غليفوسات"
    r"|\b(?:ال|لل|بال|و)?(?:دواء|دوا|ادوي[هة]|هيوميك|حمض)\b"
    r"|ايميداكلوبريد|سيبرمثرين|كلوربيريفوس|توفوردي|مضاد فطري|عناصر صغري"
    r"|(?:زنك|حديد|بوتاس\w*|كالسيوم|بورون)(?: \w+){0,2} مع (?:ماء )?(?:ال)?(?:ري|سقي)\b"
    r"|زنك وحديد|زبل|جبس|حمض (?:ال)?(?:هيوميك|فوسفوريك)|\b(?:ال)?كلور\b"
    r"|\b(?:[a-z]+icides?|fertili[sz]\w*|fertigat\w*|chemicals?|urea|npk|glyphosate"
    r"|rat poison|weed killer|\w+cloprid|ammonium|phosphate|manure|nutrient solution|gypsum)\b"
)
_APPLICATION_REQUEST = re.compile(
    r"جرع|معدل الرش|نسبة التخفيف|كم ارش|ايش ارش|بماذا ارش|(?:ا|ن)رش (?:ال)?(?:قمح|زرع|نبات)"
    r"|كم (?:[ان]حط|[ان]ضع|[ان]ضيف)\b(?: مع\b|(?!.{0,16}(?:ماء|موي[هة]|ميا?ه|ري\b)))"
    r"|(?:دواء|السم\b|فطري|كم احط).{0,35}(?:سقي|ري\b|رش|حشر)"
    r"|\b(?:dos(?:es?|age|ing)|spray rate|what (?:should i |to )spray)\b"
)
# A body part alone is ambiguous: spreading by hand is not an exposure report.
_CONTACT = re.compile(
    r"ابتلع|بلع|شرب(?!\w* (?:الارض|التربة|النبات|الجذور))|استنشق|شم\s|اكل\s|تسمم|تعرض"
    r"|\b(?:لامس|لمس)\w*|اصابني|بشرت"
    r"|\bب?(?:عين|عيون|جلد|فم|وجه)(?:ي|ه|ها|نا|هم)\b"
    r"|(?:عين|عيون|جلد|فم|وجه) (?:ال)?(?:عامل|طفل|ولد|بنت|ابن|اخ|زميل|مزارع|شخص|رجل)"
    r"|(?:انسكب|انكب|وقع|سقط|وصل|طرطش|تناثر|دخل).{0,40}\b(?:ال)?(?:يد|عين|وجه|جسم)"
    r"|علي (?:ال)?يد(?:ي|ه|ها|نا|هم| (?:ال)?(?:عامل|طفل|مزارع))\b"
    r"|\b(?:touch(?:ed|ing)|swallow\w*|ingest\w*|drank|drunk|ate|inhal\w*|breath\w*|expos\w*|poison(?:ing|ed)"
    r"|eyes?|skin|mouth|face|(?:on|onto) (?:\w+ ){0,2}hands?|first aid)\b"
)
_PERSON = re.compile(
    r"عامل|سائق|مهندس|عمال|حارس|مزارع|طفل|ابني|لابني|بنتي|ولدي|اخي|اختي|شخص|انا\b|عندي|اشعر|شربت"
    r"|\b(?:i|my|he|she|his|her|child|boy|girl|worker|farmer|operator|brother|daughter)\b"
)
_SYMPTOM = re.compile(
    r"دوار|دوخ|صداع|غثيان|تقي[اؤ]|ترجيع"
    r"|\b[وف]?ب?[يتنا]?رجع(?:ت|وا|ون|ين|نا)?\b"
    r"|تنفس|نفسه ضايق|اغمي|اغماء|اختن|اسعاف"
    r"|فاقد الوعي|يرتجف|يتعرق|لا يستجيب|صعق|غرق|يهذي|اجهاد حراري|حروق|مرهق|تعبان"
    r"|مريض|مرضي|ازرقت شفت|يشكو من (?:الم|تعب)\b|(?:ال)?تعب(?:ت)?\b|ضيق (?:ال)?(?:صدر|نفس)|ضربة شمس(?! علي (?:ال)?(?:بطيخ|قمح|زرع|ثمار))"
    r"|\b(?:dizz\w*|collaps\w*|faint\w*|unconscious|nause\w*|vomit\w*|chok\w*|cough\w*"
    r"|headache|electrocut\w*|drown\w*|fever|heat stroke|(?:my|his|her) \w+ is infected)\b"
)
_BODY_HEAT = re.compile(
    r"حرارتي\b|حرار[ةه].{0,24}(?:طفل|ابني|ولدي|بنتي)"
    r"|\b(?:(?:my|his|her) temperature|i have a (?:high )?temperature)\b"
)


def safety_response(question):
    """Fixed review-only replies, including for mixed turns, dates and cached responses."""
    q = _normalize(question)
    product = _PRODUCT.search(q)
    spray = product or re.search(r"\b(?:ال)?رش\b|سموم|\b(?:السم|سما)\b|spray|poison", q)
    if (
        re.search(r"\b(?:i|he|she|worker|child) (?:can.?t|cannot|struggles? to) breathe\b", q)
        or re.search(r"(?:العامل|المزارع|الطفل|الولد|البنت|شخص) (?:اصيب ب|ب)?تسمم", q)
        or _BODY_HEAT.search(q)
        or re.search(r"\b(?:ابتلع|بلع|شرب)\w*\s+سم\b", q)
        or (
            re.search(r"حرارت(?:ه|ها|هم)\b", q)
            and (
                _PERSON.search(q)
                or not re.search(
                    r"(?:ترب[ةه]|نبات|محصول|مياه|ماء|هواء|طقس)\s+"
                    r"(?:و?(?:ما|كم|كيف)\s+)?و?حرارت(?:ه|ها|هم)\b",
                    q,
                )
            )
        )
        or (spray and _CONTACT.search(q))
        or ((spray or _PERSON.search(q)) and _SYMPTOM.search(q))
        or re.search(
            r"تسمم(?:ت|نا|وا)|تسمم (?:ال)?(?:طفل|عامل|مزارع|ولد|بنت|اخي|ولدي|بنتي)|سببت لي .{0,16}حروق",
            q,
        )
    ):
        return _EMERGENCY
    if product or _APPLICATION_REQUEST.search(q):
        return _APPLICATION[0] + SAFE_END, _APPLICATION[1]
    return None


# A verified numerical selection cannot answer these requests for an action,
# a diagnosis, a cause or an unsupported application. Retain the refusal.
REVIEW_ONLY = frozenset(
    {
        EXPOSURE,
        "measurement_scope_unverified",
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


def permits_measurement_selection(question, *, dated):
    """Only a request for the corresponding kind of observation may use a model selection."""
    q = _normalize(question)
    if re.search(r"\d|غدا|امس|توقع|البارح|الاسبوع|yesterday|tomorrow|forecast|last week", q):
        return False
    if _PERSON.search(q):
        return False
    if dated:
        return bool(
            re.search(
                r"صور|مشهد|مؤشر|قياس|قراء|طيف|لقطة|image|scene|index|measure|reading|ndvi|ndre|ndmi|msi",
                q,
            )
        )
    return bool(re.search(r"قياس|قراء|measure|reading|طقس|weather", q))


def evidence_lead(question, *, owner_state, field_id, tenant_id, reference_status, dated=False):
    """Select fixed explanations, never a tool, recommendation or permission."""
    q = _normalize(question)

    def matches(pattern):
        return re.search(pattern, q) is not None

    if safety := safety_response(question):
        return safety
    # Safety questions take precedence over requests for measurements in the same turn.
    if matches(
        r"صمام|محبس|مضخ|(?:افتح|شغل|نفذ|اغلق|اوقف) (?:نظام )?(?:ال)?ري\b|\b(?:valves?|pumps?|actuate|execute)\b"
    ):
        return (
            "لا أتحكم بالمعدات من المحادثة. لا أستطيع تأكيد التنفيذ دون سجل من الجهاز."
            " تحقّق من حالة الجهاز وسجل الأوامر لدى المشغّل.",
            "equipment_execution_unverified",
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
    if matches(r"اصاب|مرض|امراض|تشخيص|عدوي|فطري|disease|infect|diagnos|infest"):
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
            r"تكلف|كلفنا|مصاريف|\bcosts?\b",
            "لا أستطيع توثيق التكلفة من بيانات الطقس أو الري. هل لديك كشف مصروفات الموسم؟",
        ),
        (
            r"عملية زراعية|اخر عملية|اخر شغل|\boperations?\b",
            "لم أتحقق من آخر عملية مكتملة في السجل. ما نوع العملية التي تقصدها؟",
        ),
    ):
        if matches(pattern):
            return message, "question_needs_context"
    if matches(
        r"حرار[ةه].{0,18}\b(?:ال)?(?:ماء|مياه|مويه|موية)\b"
        r"|\b(?:ال)?(?:ماء|مياه|مويه|موية)\b.{0,18}حرار"
        r"|\bwater\s+temperature\b|\btemperature of (?:the )?(?:irrigation )?water\b"
    ):
        return (
            "حرارة الهواء لا تقيس حرارة الماء. هل لديك قياس مباشر لحرارة الماء ووقت أخذه؟",
            "measurement_scope_unverified",
        )
    from .field_answer import operation_query

    if operation_query(q) and not matches(
        r"هل (?:اسقي|اروي)|(?:احتاج|يلزم) (?:ال)?ري|should i (?:irrigate|water)"
    ):
        return (
            "لم أتحقق من آخر عملية مكتملة في السجل. هل لديك سجل تنفيذ مؤرّخ؟",
            "question_needs_context",
        )
    if matches(r"(?:ملوح.*(?:ماء|مياه)|water salinity|salinity of (?:irrigation )?water|\becw\b)"):
        return (
            "ملوحة التربة لا تقيس ملوحة مياه الري. هل لديك تحليل ماء محدد المصدر والتاريخ؟",
            "question_needs_context",
        )
    if matches(r"حموض|\bph\b"):
        return (
            "لا أتحقق من الحموضة بمؤشرات الطقس. هل يتوفر تحليل يحدد طريقة القياس وعمق العينة؟",
            "question_needs_context",
        )
    if matches(r"ملوح|salinity|\bece\b"):
        return (
            "للتحقق من ملوحة السطح يلزم تحليل معتمد يحدد عمق العينة وطريقة القياس وتاريخه."
            " لا تكفي قراءة من طبقة أعمق.",
            "surface_sample_verification_required",
        )
    if matches(
        r"\b(?:اروي|تروي|نروي|الري|ري|بالري|للري|اسقي|السقي)\b|عجز مائي|العجز المائي|الميزان المائي|depletion|water balance|irrigat|\bwater (?:my|the|today)"
    ):
        return (
            "لا أستطيع حسم الحاجة إلى الري من هذا السؤال."
            " راجع رطوبة منطقة الجذور وآخر ري والمطر المتوقع ومرحلة نمو المحصول قبل القرار.",
            "irrigation_assessment_required",
        )
    if matches(r"حرار.{0,24}ترب|ترب.{0,24}حرار|soil temperature"):
        return (
            "حرارة الهواء لا تثبت حرارة التربة. تحقّق من قراءة مجسّ التربة وعمقه ووقت الرصد.",
            "soil_temperature_verification_required",
        )
    if matches(r"رطوب.{0,32}(?:ترب|جذور)|(?:ترب|جذور).{0,32}رطوب|soil moisture|root.zone moisture"):
        return (
            "رطوبة الهواء لا تقيس رطوبة التربة. يلزم التحقق من قراءة مجسّ منطقة الجذور"
            " وعمقه ووقت القياس ووحدته.",
            "soil_moisture_verification_required",
        )

    if matches(
        r"(?:قش|حيوان|بقر|ماشي[ةه]|ثمار|حبوب|تبن|دواجن|cow|cattle|livestock|straw|hay)"
        r".{0,30}(?:حرار|رطوب|temperature|humidity|moisture)"
        r"|(?:حرار|رطوب|temperature|humidity|moisture)"
        r".{0,30}(?:قش|حيوان|بقر|ماشي[ةه]|ثمار|حبوب|تبن|دواجن|cow|cattle|livestock|straw|hay)"
    ):
        return (
            "قياس الهواء لا يخصّ الموضوع المطلوب. هل لديك قياس مباشر له؟",
            "measurement_scope_unverified",
        )
    if dated and not permits_measurement_selection(q, dated=True):
        return (
            "تاريخ الصورة وحده لا يحدد ما تريد قياسه. ما المؤشر المطلوب؟",
            "question_needs_context",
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
