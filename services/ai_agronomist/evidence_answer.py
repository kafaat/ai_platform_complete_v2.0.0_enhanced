"""Classify requests and explain safety boundaries before resolving field observations."""

from __future__ import annotations

import os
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
    # «رجّع» is to vomit, «رجع» to come back: the mark is all that tells them apart.
    text = re.sub(
        r"\b[وف]?ب?[يتن]?[\u064b-\u0652]*رج[\u064b-\u0650]*\u0651[\u064b-\u0650]*ع(?=\W|$)(?! (?:ال|لل))",
        "استفرغ",
        text,
    )
    text = re.sub(
        r"\bرج[\u064b-\u0650]*\u0651[\u064b-\u0650]*ع[\u064b-\u0652]*(?:ت|نا|وا)[\u064b-\u0652]*(?=$| (?:بعد|من|دم|كل|اليوم|أمس|امس)\b)",
        "انا استفرغ",
        text,
    )
    # «أستفرغ» is «I vomit»; without its hamza it would read as «he vomited».
    text = re.sub(r"\b([وف]?)أ(ستفرغ|ختنق|تقي[أؤا]|رتجف|رتعش|كح|نزف)\b", r"\1انا ا\2", text)
    text = "".join(c for c in text if unicodedata.category(c) not in {"Mn", "Cf"})
    return text.translate(str.maketrans("أإآى", "اااي", "ـ"))


#: A need or a time to come: beside a cost it is still the question.
_NEEDS_WATER = (
    r"\b[وف]?[انتي](?:روي|سقي)\b|\bال(?:قادم|جاي|تالي|مقبل)|[انتي]?حتاج|لازم"
    r"|\b(?:انصح|افعل)|غدا\b|\bبكر[هة]\b|\b(?:should|needs?|next|tomorrow)\b"
)
#: A chemical by its name: no other word in the question takes the refusal away.
_CHEMICAL = (
    r"جرع|سماد|اسمد|تسميد|مبيد|يوريا|كيماوي|كيميا[ئء]|[غج]لا?يفوسات|ملاثيون|ملاتيون|فوستوكسين|راوند ?اب|امونيوم|فوسفات|سلفات"
    r"|نترات (?:ال)?(?:كالسيوم|بوتاسيوم)|عناصر (?:ال)?صغر|مضاد (?:ال)?فطر"
    r"|\b(?:ال|لل|بال|و)?(?:هيوميك|توفوردي)\b|\bالسم\b"
    r"|كلوبريد\b|\w\wمي?ثرين\b|ريفوس\b|فوسيت\b"
    r"|كم (?:[ان]حط|[ان]ضع|[ان]ضيف)\b(?: مع\b|(?!.{0,16}(?:ماء|موي[هة]|ميا?ه|ري\b|بذور|بذار|حساس|مجس)))"
    r"|(?:كيس|اكياس|كيلو|طن) (?:ال)?داب\b|\bكبريتات|(?:[بم]ا|في?ر)مكتين\b|\bسم (?:ال)?(?:فئران|فيران|فار)\b"
    r"|(?:\b(?:كيف|كيفي[هة]|طريق[هة]|اريد|ابي|ابغي) |\bل)[ان]?قتل (?:ال)?(?:حشائش|اعشاب|حشرات|طحالب|ديدان|فطر|فئران)"
    r"|\bكم (?:مل|لتر|جرام|غرام|ملعق[هة]|كيلو|غطاء) (?:من )?(?!(?:ال)?(?:ماء|موي|ميا|ديزل|سولار|بنزين|وقود|مطر|زيتون|تمر|بلح|بطاطس|طماطم|سمسم|عنب|حليب|لبن|قمح|حب))"
    r".{2,30}لكل (?:لتر|دب[هة]|خزان|برميل|سطل|تنك)"
    r"|\b(?:ملح|خل|صابون) (?:لل|(?:علي|يقتل|ضد) (?:ال)?)(?:حشيش|حشائش|اعشاب)"
    r"|weed killer|rat poison|\b(?:dos(?:es?|age|ing)|fertili[sz]\w*|(?:pest|herb|insect|fung)icides?|urea|glyphosate|roundup|phostoxin|malathion|npk|dap|ammonium|phosphate|chemicals?"
    r"|fertigat\w*|\w+cloprid|nutrient solution|(?:humic|phosphoric) acid)\b"
)
#: What is also found in soil, in water or in a tank. A question made wholly of the words of a
#: measurement keeps its answer, unless it asks how much to add.
_ADDITIVE = (
    r"\b(?:ال|لل|بال|وال|و)?(?:دواء|دوا|ادوي[هة]|جبس|كلور|زبل|حمض|كبريت)\b|\b(?:gypsum|manure|sul(?:f|ph)ur)\b"
    r"|(?<!خزان )(?<!باب )(?<!انبوب )(?:زنك|حديد|بوتاس\w*|كالسيوم|بورون)(?: \w+){0,2} مع (?:ماء )?(?:ال)?(?:ري|سقي)\b"
    r"|\bchlorine\b|(?<!too )(?<!soil )\bacid\b(?! (?:soils?|rain))"
)
_ADDITIVE_NAME = (
    r"(?:دواء|دوا|ادوي[هة]|جبس|كلور|زبل|حمض|كبريت|gypsum|manure|sul(?:f|ph)ur|chlorine|acid)"
)
_ADDS = (
    r"\b[انتي]?(?:حط|ضع|ضيف|رش|عطي|ستخدم|ستعمل|خلط|ذيب|صب)\b|\b(?:كمي[هة]|معدل|مقدار|خلط)\b"
    r"|\b(?:كيلو|جرام|غرام|لتر|مل|طن|كيس|اكياس|ملعق[هة]|ملاعق|حب[هة]|شيكار[هة])\b"
    r"|كم (?:ال)?(?:(?:دواء|دوا)\b|(?:جبس|كلور|زبل|حمض|كبريت)\b(?! في\b))|\b(?:apply|add|use|rate|kg|how much (?:gypsum|manure|sul(?:f|ph)ur))\b"
)
#: A question for a measurement says nothing beside these words. A list of measuring words let every
#: request through that named one of them: «كم أحتاج جبس حسب تحليل التربة».
_OF_A_MEASUREMENT = frozenset(
    "هل ما هو هي كم متي اخر كيف ليش لماذا في فيه فيها من بعد قبل و الان اليوم امس يوم يومين بيومين ايام اسبوع باسبوع"
    " كان كانت موجود موجوده موجودة زاد زادت ارتفع ارتفعت انخفض انخفضت نزل نزلت"
    " عندي هناك يوجد توجد وصلت وصل صار صارت اخر"
    " التربه التربة تربتي تربه تربة الارض ارضي الحقل حقلي الماء ماء المياه مياه مويه الموية الري السقي البئر بئر"
    " البير الخزان نسبه نسبة درجه درجة مستوي محتوي محتواها قراءه قراءة قراءات قياس تحليل نتيجه نتيجة سعر اسعار"
    " رطوبه رطوبة الرطوبه الرطوبة ملوحه ملوحة الملوحه الملوحة حراره حرارة الحراره الحرارة حموضه حموضة الحموضه الحموضة"
    " عالي عاليه عالية زايد زائد زياده زيادة مرتفع مرتفعه مرتفعة منخفض منخفضه منخفضة طبيعي طبيعيه طبيعية"
    " يضر تضر النبات المحصول مزرعتي دجاج يرفع ترفع يزيد تزيد يخفض تخفض يغير يؤثر"
    " is are the my in of at after before what was were and there does it now today yesterday last"
    " soil water field well tank content level reading test analysis balance price"
    " salinity moisture temperature ph high low normal raise raises lower lowers change changes did drop dropped rise rose".split()
)
#: The additive itself is counted, not its share of the soil or the water.
_ITS_AMOUNT = (
    rf"\bكم (?:من (?:ال)?)?{_ADDITIVE_NAME}\b|\bكم (?:ال)?{_ADDITIVE_NAME} في (?:ال)?(?:خزان|حقل|مزرع)"
    rf"|{_ADDITIVE_NAME} في (?:ال)?(?:خزان|حقل|مزرع[هة]) كم\b"
    rf"|(?<!نسبه )(?<!نسبة )(?<!درجه )(?<!درجة )(?<!مستوي )(?<!سعر )\b(?:ال)?{_ADDITIVE_NAME} كم\b"
    rf"|\bwhat {_ADDITIVE_NAME}\b(?! (?:content|level))"
)
#: Without one of these the question may be how much to add, or when: see ``_is_content``.
_MEASURED_WORD = (
    r"ملوح|رطوب|حرار|حموض|\bدرج[هة]\b|\bنسب[هة]\b|مستوي|محتوي|تحليل|قراء|قياس|سعر|اسعار|عالي|زا[يئ]د|مرتفع|منخفض"
    r"|\b(?:high|low|price|content|level|salinity|moisture|temperature|ph|test|analysis)\b"
)


def _is_content(q):
    """What the soil or the water holds, asked without a measuring word: «هل في التربة جبس».

    A tank, a field or a farm is where it is added, and a time is when, so neither is enough.
    """
    if re.search(
        r"\b(?:قبل|بعد|before|after|when)\b|\bكم (?:يوم|ساع|مر[هة]|مرات|اسبوع|شهر)"
        r"|\bمتي\b(?! (?:زاد|ارتفع|انخفض|نزل|نقص|اخر))",
        q,
    ):
        return False
    return bool(
        re.search(
            r"\bفي (?:ال)?(?:ترب|ماء|ميا|مي[هة]|موي|بئر|بير)|\bin .{0,12}(?:soil|water|well)\b", q
        )
        or (re.search(r"\bفي(?:ه|ها)\b", q) and not re.search(r"\bكم\b", q))
    )


#: The owner's reclamation record holds a planning estimate of gypsum and a class of the land. A
#: question for them says nothing else: one word more, and it is a request for an amount.
_GYPSUM_ESTIMATE = r"\bتقدير\W+(?:ال)?جبس\b|\bestimated\W+gypsum\b|\bgypsum\W+estimate\b"
_OF_THE_ESTIMATE = frozenset(
    "ما هو كم اعرض تقدير الجبس جبس وتصنيف تصنيف وصنف صنف قدره قدرة الارض ارضي لارضي للارض في"
    " الحقل حقلي للحقل لحقلي المحفوظ المسجل"
    " what is the show estimated estimate gypsum need requirement and land class capability of for"
    " my field stored".split()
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
    r"|last (?:irrigat|water(?:ed|ing)\b)|when (?:did|was) .{0,24}(?:irrigat|water(?:ed|ing)?\b)"
)
#: Beside these the last irrigation is a circumstance: the question is for something else.
_NOT_ITS_DAY = (
    r"ملوح|رطوب|حرار|حموض|\bph\b|عجز|ميزان|مطر|امطار|هطل|هطول|رياح|ndvi|ndmi|ndre|\bmsi\b"
    r"|balance|meter|deficit|depletion|moisture|salinity|temperature|humidity|\brain"
)
#: Nor when it is weighed: was it enough, may it be the last before harvest.
_WEIGHED = (
    r"[تي]كفي|كافي|كفاي[هة]|(?:قبل|قبيل) (?:ال)?حصاد|enough|sufficient|before (?:the )?harvest"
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
    r"(?:\b(?:ال|لل|و)?(?:عامل(?:[هة]|ي|نا)?|عمال(?:ي|نا|هم)?|حارس|سائق|مهندس|مزارع|طفل(?:[هة]|ي|تي)?|اطفال|ولدي?|اولاد|بنتي?|شخص|انسان|رجل|زميلي?|عيل|عيال|جاهل|جهال|ابني|اخي|اختي|زوجتي|امي|ابي|ابوي|راعي|شغال|عمي|خالي|انا)\b"
    r"|\b(?:workers?|child|children|person|man|woman|son|daughter|husband|wife|mother|father|brother|sister|boy|girl|baby|kids?|farmer|i)\b)"
)
#: What may stand between a person and the illness. Any other word may be the one that is ill:
#: «المهندس يقول الصمام لا يستجيب», «المزارع يقول القمح تسمم من الملح».
_THEN = (
    r"(?: (?:اليوم|امس|الان|جدا|قد|صار|صارت|كان|كانت|عندي|عندنا|عنده|عندها|عندهم|معه|معها|فيه|جاه|جاءه"
    r"|حصل له|صار له|اصيب|اصابه|فجا[هة]|ملقي|هنا|high|very|is|was|got|gets|has|had|just|suddenly|running|with|an?))*"
)
#: Not a person, so not a person's illness.
_THING = (
    r"(?:(?:ال|لل|ل)?(?:ترب|ارض|حقل|جو\b|هواء|محرك|مخزن|ما[ءئ]\b|موي|قمح|نبات|زرع|زراع|محصول|شجر|ورق|اوراق"
    r"|ذر[هة]\b|شتل|بطاطس|بطاطا|طماطم|بطيخ|عنب|موز|خيار|فلفل|خضار|فاكه|ثمار|ثمر\b|بذور|حبوب|بيت|صوب|خزان|برسيم"
    r"|مزرع[هة]|مجس|حساس|جهاز)|plants?\b|crops?\b|tomato|wheat|leaf|leaves|corn\b|potato)"
)
_HEAT = r"(?:حرار[هة]|حمي\b|حمه\b)"
_HOT = _HEAT + r"(?! (?:(?:عالي|مرتفع|شديد)[هة] )?(?:في |ب)?" + _THING + r")"
#: A person's illness, never the heat, the roots' suffocation or a sunflower («دوار الشمس»).
#: A word that a plant or a machine can also carry («تعبان», «غرق») counts right beside the person
#: only. Every other answer ends with the medical sentence, so a doubtful wording is left to it.
_UNWELL = (
    # whatever the person: nothing in a field has these
    r"\b(?:ال|ب|وب|و)?(?:قيء|غثيان|اغماء|صداع|دوخ[هة]?|ترجيع)\b|\b[وب]*دوار\b(?! (?:ال)?شمس)|\bدا[يئ]خ[هة]?\b|\b[ايت]ستفرغ|\bيتقي|\bتتقي[اؤ]"
    r"|\b[وف]?(?:ا|م|ي)غمي\b|\bمحموم(?:[هة]|ين)?\b|\bمغشي|\bفقد (?:ال)?وعي(?! ب(?:اهمي|خطور|ضرور|قيم))|\b[يت]?تشنج"
    r"|(?:صعوب[هة]|ضيق) (?:في |ب)?(?:ال)?(?:تنفس|نفس|صدر)\b|\bو?(?:لا|ما) [يت]تنفس(?! من كثر)|\b[يت]تنفس بصعوب|\b(?:لدغ|لسع)(?:ه|ها|ت|ته|تها|ني|تني)\b(?! (?:ال)?(?:شمس|حر|برد|صقيع))"
    r"|\b(?:قادر|[ايت]قدر|[ايت]ستطيع)\w* (?:[اينت]تنفس|التنفس)\b|\bقرص(?:ه|ها|ته|تها|ني|تني) (?:ال)?(?:عقرب|حي[هة]|ثعبان|نحل[هة]?|عنكبوت)"
    r"|\b(?:عضت|لدغت|لسعت)(?:ه|ها|ني|هم)?\b(?= (?:ال)?(?:حي[هة]|ثعبان|افعي|عقرب))|\b(?:حي[هة]|ثعبان|افعي|عقرب) (?:عض|لدغ|لسع)"
    r"|\b[يت]?وجع(?:ني|ه|ها)\b|\bما (?:[يت]صحي|صحي|صحت)\b(?! الا)|\b[وي]?[يت]?نزف\w* (?:من (?:يد|رجل|راس|وجه|انف|فم)|دم)"
    r"|\bانقطعت? (?:يد|اصبع|اصابع|رجل|ذراع)(?:ي|ه|ها)\b|\b(?:snake|scorpion|spider|dog) (?:bit|stung)\b"
    r"|\b[وف]?انكهرب(?:ت|وا)?\b|\bالكهرباء? (?:ضربت|مسكت|صعقت) (?!(?:ال)?(?:مضخ|محرك|جهاز|لوح))"
    r"|\b(?:he|she|i|son|daughter|child|baby|worker|wife|husband|person|man|woman|boy|girl)\b(?: (?:is|am|was|were|has|been|got|just))* poisoned\b(?! (?:the|my|some|our) )"
    r"|(?s:^(?!.*" + _THING + r").*\bضرب[هة] (?:ال)?(?:حر|حرار[هة]|شمس)\b)"
    r"|\b(?:عندي|عنده|عندها|عندهم|معي|معه|معها) " + _HOT + r"|\bحرارتي\b"
    r"|\b(?:الم|وجع) (?:في )?(?:ال)?(?:صدر|بطن|راس)|\bتسممت من (?:ال)?(?:مبيد|سم|رش)"
    r"|\b(?:vomit\w*|dizz\w*|nausea|faint(?:ed|ing)|headache|seizures?|convuls\w*|snake ?bite)\b"
    r"|\bheat ?stroke\b(?!.*" + _THING + r")"
    r"|(?<!roots )(?<!plants )\b(?:not|can.?t|cannot|trouble|difficulty) breath(?:ing|e)\b"
    r"|\bbitten by (?:an? |the )?(?:snake|scorpion|dog|spider)|\belectrocut|\bصعقت?(?:ه|ها|ني|هم)\b"
    r"|\b(?:his|her|my body|body) temperature\b(?! (?:of (?:the |my |an? )?(?:cow|cattle|calf|sheep|goat|animal)|sensor|reading|probe|data|log|record|chart|map))"
    r"|\bmy temperature (?:is|was|went)? ?(?:very |too )?(?:high|up\b|rising|3[789]|4[0-2])"
    r"|\bi have an? (?:high )?(?:temperature|fever)\b(?! (?:sensor|reading|probe|data))"
    r"|\bارتفعت حرارت(?:ي|ه|ها|هم)\b(?<!محرك ارتفعت حرارته)(?! "
    + _THING
    + r")|\bنفس(?:ه|ها|ي) (?:ضايق|ضيق|انقطع|مقطوع)"
    r"|\bاصابني\b(?! (?:ال)?(?:جراد|دود|حشر|فطر|صدا|حزن|احباط|قلق|ملل|ندم|ضرر|خسار))|\bfirst aid\b|\bاصبت ب(?!امطار|خسار|احباط|ضرر|قلق|خيب)|\bشربت\b.{0,24}\bو?تعبت\b"
    r"|\b(?:he|she)\b(?: \w+)? (?:collapsed|fainted|is (?:sick|ill|unwell))\b"
    r"|\b(?:my|his|her) (?:hand|arm|leg|foot|eye|skin|finger)s? (?:is|are|got|looks?) (?:infected|burn\w*|swollen|red)\b"
    r"|\bحرار[هة] (?:3[89]|4[0-2])\b (?:خطير[هة] |مضر[هة] |عالي[هة] )?(?:عند |مع |علي )?"
    + _PERSON
    + r""
    r"|\bحروق\w* .{0,12}\b(?:(?:يد|جلد|عين)(?:ي|ه|ها|هم)|وجه(?:ي|ه))\b"
    r"|(?<!زراعة )(?<!زراعه )(?<!زرع )\b(?:ال)?دوار\b(?! (?:ال)?شمس)"
    r"|\b(?:شرب|بلع|ابتلع|استنشق|اكل)\w*(?! (?:ال)?(?:دود|حشر|جراد|طيور|عصافير|فئران)| (?:من )?"
    + _THING
    + r")(?: (?!رغم\b)[^\d\W]\w*){0,3} (?:ال)?(?:مبيد|سما?)\b"
    r"|"
    + _PERSON
    + r"(?: \w+)? (?:بلع|ابتلع)ت?\b(?! "
    + _THING
    + r")|"
    + _PERSON
    + r"(?: \w+)? (?:شرب|اكل|اخذ)ت? (?:من )?(?:ال)?(?:دواء|دوا) (?:ال)?(?:بقر|غنم|ماشي|حيوان|دجاج)|\b(?:بلع|ابتلع)ت? "
    + _PERSON
    + r"|\bشرب\w*(?: \w+){0,2} من (?:ال)?(?:عبو[هة]|علب[هة]|قارور[هة]|جركن)(?! (?:ال)?ما[ءئ])"
    r"|\b(?:drank|swallowed|inhaled|ate)\b.{0,16}(?:icide|poison)"
    r"|(?:مبيد|سماد|رش|سم|كيماوي|كيميائي[هة]?)\b.{0,24}"
    + _BODY
    + r"|"
    + _BODY
    + r".{0,24}(?:مبيد|سماد|كيم)"
    r"|(?:icide|spray|chemical)\b.{0,24}\b(?:my|his|her|their) (?:eyes?|skin|mouth|face)\b"
    # beside a person
    r"|\b(?:تسمم|اختنق|غرق|انصعق)ت? "
    + _PERSON
    + r"|"
    + _PERSON
    + _THEN
    + r" (?:ب|ال|ب?حال[هة] )?(?:م?تسمم\w*|(?:اختنق|اختناق|يغرق|غرق)(?! ب(?:ال)?(?:ديون|شغل|عمل|هم))|يهذي|(?:لا|ما) يستجيب(?! ل)"
    r"|يرتجف|يتعرق|unconscious|fever\w*|collapsed|poisoned)\b(?! (?:the |my )?(?:weeds?|pests?|rats?|mice|insects?)\b)"
    r"(?! " + _THING + r")"
    r"|" + _PERSON + _THEN + r" (?:درج[هة] )?حرارت(?:ه|ها|هم)\b"
    r"|" + _PERSON + _THEN + r" " + _HEAT + r" (?:في|ب) ?(?:ال)?(?:حقل|مزرع)"
    r"|" + _PERSON + r".{0,24}\bو(?:لا يستجيب|يرتجف|يتعرق)\b"
    r"|" + _PERSON + r".{0,24}\b(?:ضرب[هة] (?:ال)?(?:حر|شمس)|heat ?stroke|(?:high|has a) fever)\b"
    r"|\bضرب[هة] (?:ال)?(?:حر|شمس) لل?(?:عامل|عمال|مزارع|طفل|شخص|ابن|ولد|بنت)"
    r"|"
    + _PERSON
    + r".{0,24}\bو(?:تسمم\w*|اختنق|يهذي|غرق|حرارته (?:عالي|مرتفع))\b(?! "
    + _THING
    + r")"
    r"|" + _PERSON + _THEN + r" " + _HEAT + r"(?= (?:عالي|مرتفع|شديد|وترجيع|وقيء)|\s*[؟?.!]*$)"
    r"|" + _PERSON + _THEN + r" (?:ب)?ضرب[هة] (?:ال)?(?:حر|شمس)"
    r"|" + _PERSON + r".{0,24}\b(?:شرب|بلع|ابتلع|استنشق|اكل)\w* (?:ال)?سماد"
    r"|" + _PERSON + r"(?: \w+)? (?:[يت]شكو|[يت]شكون|[يت]شتكي|[يت]شتكون|[يت]عاني|[يت]عانون)"
    r" من (?:ال)?(?:حرار[هة](?! (?:ال)?(?:صيف|جو))|حمي\b|الم\b|تعب\b|ضيق(?= (?:في |ب)?(?:ال)?(?:تنفس|نفس|صدر)\b|\s*[؟?.!]*$))(?! "
    + _THING
    + r")"
    r"|\bاجهاد حراري لل(?:عامل|عمال|مزارع|طفل|اطفال|شخص|ناس|بشر)"
    r"|" + _PERSON + r"(?: (?:اليوم|جدا|صار|كان|عندي|عندنا|is|got|feels?|am|was|became))?"
    r" (?:(?:تعبان|مرهق)(?:[هة]|ين)?(?! من (?!(?:ال)?(?:حر|شمس|مبيد|رش|سم|كيم)))|مريض[هة]?|مرضي?|اصيب|sick|ill|unwell)\b(?! "
    + _THING
    + r")"
    r"|\b(?:ال)?حرار[هة] (?:ال)?(?:عامل|عمال|طفلي?|شخص|ولدي?|ابني|بنتي?|زوجتي|امي|ابي|اخي|اختي)\b"
    r"|\b(?:son|daughter|child|baby|worker|wife|husband|person|man|woman|boy|girl)(?:.?s)? (?:body )?temperature\b"
)
_SOMEBODY = (
    r"\b(?:و|ل|لل|ب)?(?:ابنت|بنت|ابن|ولد|صاحب|صديق|جد|جار|خال|عم|عمت|زوج|زوجت|ام|اب|اخ|اخت|جسم|بطن|صدر|راس|قلب|نفس)(?:ي|ه|ها|نا|هم)\b"
    r"|\b(?:ال)?(?:رضيع|ناس|جسم|عائل[هة]|حرم[هة]|شيخ)\b|\b[انتي]?(?:شعر|حس) ب|حرارت(?:ي|هم)\b|عندي (?:حرار|حمي)|مريض|لدغ|لسع"
    r"|\b(?:he|she|him|her|his|we|body|baby|boy|girl|father|mother|brother|sister|daughter|wife|husband|people|someone"
    r"|somebody|kid|kids|friend|uncle|pain|fever|sick|ill|hurts?)\b"
)
#: What was sprayed or spread, wider than the refusal of an amount: «سم الرش» may have been swallowed.
_POISON = (
    r"مبيد|سماد|اسمد|كيميا|كيماو|يوريا|سموم|\b(?:ال|لل|بال|و)?(?:رش|سما?)\b|\bرشيت"
    r"|spray|poison|fertili[sz]|chemical|weed killer|icides?\b"
)
_TAKEN = (
    r"\b[وف]?(?:ابتلع|بلع|شرب|استنشق|تنفس|تسمم|لامس|لمس|تلوث)\w*(?! (?:\w+ )?"
    + _THING
    + r")|\b[وف]?(?:شمت?|اكلت?|ذاقت?)\b(?! (?:من )?"
    + _THING
    + r"| (?:ال)?(?:دود|حشر|جراد))|\b[وف]?(?:طاح|سقط|تعب|حامل)\b(?! "
    + _THING
    # what is carried or falls, and what tires without being a chemical
    + r"| (?:ال)?(?:مطر|ثلج|برد|ندي|سماد|مبيد|كيس)| \w+ (?:ال)?كيس|.{0,16} من (?:ال|ارتفاع )?(?:تكلف|سعر|اسعار|غلاء|حشائش|شغل|حفر))"
    r"|\b[وف]?تعرض(?:ت|نا)?\b"
    r"|\b(?:touch(?:ed|ing)|swallow\w*|ingest\w*|drank|drunk|inhal\w*|breath(?:ed|ing) in|exposed|poisoning)\b"
    # locusts and birds eat too
    r"|\b(?:i|we|he|she|son|daughter|child|children|baby|kids?|boy|girl|workers?|man|woman)(?: \w+)? ate\b"
)
_ON_THE_BODY = (
    r"\b[بل]?(?:عين|عيون|جلد|فم|وجه)(?:ي|ها|نا|هم)\b(?! (?:ال)?(?:سفل|علوي))|\bعلي يد(?:ي|ه|ها|نا|هم)\b"
    r"|\bعلي يد (?:احد )?"
    + _PERSON
    + r"|\b(?:علي |في |ل|ب)(?:ال)?(?:عين|عيون|جلد|فم|وجه|جسم)(?:ه)? ?(?:احد )?"
    + _PERSON
    + r"|(?:انسكب|انكب|وقع|سقط|طرطش|تناثر|دخل).{0,40}\b[بل]?(?:ال)?(?:يد|عين|وجه|جسم|جلد)(?:ي|ه|ها|هم)?\b"
    r"|\b(?:in|into|on|onto) (?:my|his|her|their|(?:the |an? )?\w+.s) (?:\w+ )?(?:hands?|eyes?|skin|mouth|face)\b"
)
_SYMPTOM = (
    r"دوخ|\b[وف]?دخت\b|\b[وف]?[اي]?كح\b|\bيسعل|\bحك[هة]\b|صداع|غثيان|تقي[اؤ]|يرتجف|يتعرق|اسعاف"
    r"|\b(?:dizz\w*|faint\w*|nause\w*|cough\w*|headache|cannot see)\b"
)
#: Pests come back, crops collapse and fertilizer burns leaves: these count with a person as their subject.
_SHARED_SYMPTOM = (
    r"(?:"
    + _PERSON
    + r"|"
    + _SOMEBODY
    + r")(?: (?:بعد|من|اليوم|امس|عنده|عندها|صار|قام|بدا|started|was|is|has|had|after|just|got))?"
    r" (?:[وف]?ب?[يت]?رجع(?:ون|وا|ت)? من (?:ال)?(?:(?:ريح[هة] |رائح[هة] )?(?:ال)?(?:مبيد|سم)|(?:ريح[هة]|رائح[هة]) (?:ال)?(?:رش|سماد))|حروق|collaps\w*|chok\w*|fell (?:down|over)|burn(?:ing|ed|t)\b)"
    r"|\bحروق.{0,12} (?:في|ب|علي) (?:ال)?(?:يد|جلد|وجه|عين|جسم)|\b(?:my|his|her|their) (?:hands?|arms?|eyes?|skin|mouth|face|throat|chest|lungs?) (?:(?:is|are) burning|burns?|stings?)\b"
)


#: The harm says itself whose it is, whatever animal stands beside: «البقرة رفستني».
_ME = r"(?:^|\b(?:انا|اني|و|لقد|قد|لو|اذا|ماذا لو|اليوم|امس) )"
_LIMB = r"(?:يد|ايد|رجل|ذراع|عين|عيون|صدر|بطن|راس|ظهر|جلد|وجه|حلق|اصبع|نفس)(?:ي|نا)\b"
#: People counted without a name: «اختنق اثنان داخل الصومعة».
_SOME = r"(?:اثنان|اثنين|ثلاث[هة]|اربع[هة]|خمس[هة]|عد[هة]|بعض|[2-9])"
#: «المزارع» is left out: it is the farms as well.
_OURS = r"(?:(?:ال)?(?:عامل|عامل[هة]|طفل|حارس)|ولدي|ابني|بنتي|ابوي|والدي|امي|اخي|اخوي|زميلي|زوجتي|جارنا)"
#: The parts of a body and whose they are; a part speaks for itself when it is the speaker's.
_PART = r"(?:يد|ايد|رجل|ذراع|ساق|قدم|كف|اصبع|اصابع|ظهر|راس|رقبت|رقب[هة]|كتف|فخذ|ركبت|ضلوع|جمجم[هة])"
#: «ساقها» is the maize's and «يدها» the hoe's.
_ON_HIM = _PART + r"(?:(?:ي|نا)\b| (?:ال)?(?:عامل|طفل|ولد|شغال|ولدي|ابني|اخي|بنتي)\b)"
_HE_OR_SHE = (
    r"\b(?:i|we|he|she|they|someone|somebody|(?:my |the |a )?(?:son|daughter|child|children|baby|kids?|boy|girl|workers?|man|woman|wife|husband|father|mother|brother|sister|farmer|friend))"
    r"(?: (?:is|am|are|was|were|has|have|had|been|got|just|now|all|accidentally|then|and|fell|almost|suddenly))* "
)
_HARM_TO_ME = (
    # Each of these names the person beside the harm. «كهربنا البئر» is electrified and «محرك رأسي
    # يدور» is vertical; five that choked may be seedlings and a clot may be in the milk.
    r"\b[وف]?كهربتني\b|\b[وف]?كهربني (?:ال)?سلك\b|\b"
    + _OURS
    + r" (?:(?:عنده|عندها|جته|جتها|جاته|جاه|اصابته|صابته) )?(?:(?:نوب[هة]|ازم[هة]|سكت[هة]|ذبح[هة]) (?:قلبي|صدري|دماغي)[هة]|جلط[هة])\b"
    r"|(?<!محرك )\b[وف]?راسي (?:[يت]دور|[يت]لف) (?:من (?:ال)?(?:ريح[هة]|شمس|حر)\b|وانا (?:(?:اشتغل )?(?:في|تحت) (?:ال)?(?:حقل|مزرع[هة]|شمس|حر)|واقف|ارش|اسقي|احصد|ما اقدر (?:اوقف|اقف|امشي|اشوف))\b)"
    r"|\bpoisoned (?:workers?(?! (?:\w*bees?|ants?|termites?|wasps?)\b)|person|child|children|boy|girl|kids?)\b"
    r"|\b[وف]?(?:لدغ|لسع)ت? (?:(?:ال)?(?:ثعبان|عقرب|حنش|حي[هة]|افعي|دبور) |(?:(?:ال)?نحل[هة]? )?(?!(?:ال)?عامل[هة]))"
    + _OURS
    + r"\b|\b(?:علاج|اعراض|اسعاف) التسمم\b.{0,20}\bلل?(?:انسان|عامل|عمال|شخص|طفل|اطفال)\b"
    r"|\b[وف]?(?:تسمم|اختنق)ت? (?:"
    + _SOME
    + r" )?(?:من )?(?:ال)?(?:عمال|عاملين|اطفال)\b(?! (?:ال)?(?:نحل|نمل))|^(?:تسمم|اختنق) "
    + _SOME
    + r" داخل (?:ال)?(?:صومع[هة]|بئر|بير|بيار[هة])\b"
    r"|\b(?:انصب|انسكب|انكب)ت?(?: \w+){0,2} (?:ال)?(?:حمض|اسيد|مبيد|مغلي|ساخن|بنزين|ديزل|صودا)(?: \w+){0,2} علي "
    + _ON_HIM
    + r"|\b[وف]?(?:يدي|رجلي|ظهري|رقبتي|ذراعي) (?:ما|لا) [يت]تحرك\b|\b[وف]?[ات]?(?:تورم|انتفخ|ورم)ت? (?:"
    + _LIMB
    + r"|(?:يد|رجل|عين|وجه) (?:ال)?(?:عامل|طفل)\b)"
    r"|\b(?:son|daughter|child|baby|kids?|boy|girl|(?<!ant )(?<!ants )(?<!termite )(?<!bee )(?<!wasp )workers?) ate\b(?! (?:at|lunch)\b)(?: \w+){0,3} bait\b"
    r"|\b[وف]?(?:رفس|عض|نطح|ركل|دهس|دعس)ت?(?:ني|نا)\b|\b[وف]?(?:رفس|عض|نطح|ركل|دهس)ت?(?! \w+ (?:ال)?كر[هة]\b)(?: (?:ال)?(?:ثور|حصان|حمار|بقر[هة]|جمل|كلب|كبش))? (?:"
    + _PERSON
    + r"|(?:ابن|بنت|ولد|اب|اخ|اخت|ام|زوجت|عم|جار|صديق)(?:ي|نا)\b)"
    r"|(?:طاح|وقع|سقط|داس)\w* علي "
    + _LIMB
    + r"|(?:حقن|ابر[هة]).{0,24}\b"
    + _LIMB
    + r"|\b[وف]?"
    + _LIMB
    + r"(?: \w+)? (?:انكسر|احترق|انجرح|م?تورم|[يت]حرق|[يت]وجع|[يت]ولم|ضايق|ضيق|[يت]نزف|ما (?:ت|ي)شوف)"
    r"|\b[يت](?:حرق|وجع|ولم)ني\b|\b[وف]?(?:دخت|طحت|مرضنا|تسممنا)\b|\bاغمي علي(?:ا|نا)?\b"
    r"|\b[وف]?(?:انا|اني|صرت|صرنا|بديت|قمت|احس)(?: (?:اني|انا))? [ان](?:ستفرغ|ختنق|تقيا|رتجف|رتعش|كح|نزف)\b"
    r"|" + _ME + r"(?:(?:شرب|بلع|ابتلع|استنشق)(?:ت|نا)?|(?:حقن|اخذ|اكل|شم)(?:ت|نا|يت))(?! "
    r"(?:ال)?(?:بقر|غنم|نعج|شا[هة]|عجل|ثور|خروف|كبش|تيس|جمل|حصان|حمار|كلب|معز|ماعز|عنز|ناق|دجاج|حيوان|ماشي|طيور|دود|جراد|حشر|ترب|ارض|شجر|نبات|جذور))"
    r"(?: \w+){0,2} (?:ال)?(?:مبيد|سم|سموم|دواء|دوا|حبوب|لقاح|مرشوش)\b"
    r"|\b(?:واحد|احد|حد|احدهم|شخص|رجال)\b(?: \w+){0,2} (?:طاح|طايح|سقط|فاقد|مغمي|ما (?:يرد|يتحرك|يصحي|يتنفس))"
    r"|\b(?:لقي|وجد)(?:ت|نا|ناه|ته|ناها|تها)\b(?: \w+)? (?:طايح|مغمي|فاقد)|\b(?:فاقد|فقد|فقدت|ضيعت|ضاع) (?:ال)?وعي(?! ب(?:اهمي|خطور|ضرور|قيم))"
    r"|"
    + _PERSON
    + r"(?: \w+){0,5} [يت]?(?:كح|عطس|بصق|نزف|تقيا) دم\b|"
    + _PERSON
    + r" (?:[يت]?تسمم(?:ت|وا|ون)?)\b(?! "
    + _THING
    + r")|"
    + _HE_OR_SHE
    + r"(?:collaps\w+|passed out|unconscious|vomit\w*|shaking|trembling|not waking|faint\w*|chok\w+|sick\b(?! of)|(?:cannot|can.?t|not) breath\w*)"
    r"|"
    + _HE_OR_SHE
    + r"(?:drank|drunk|swallowed|ingested|inhaled|injected|ate)\b(?: \w+){0,4} (?:medicine|\w*icide|poison\w*|pills?|vaccine|dewormer|drench|chemicals?)\b"
    # Acid is injected into drip lines every week; only one who drank it is hurt.
    r"|"
    + _HE_OR_SHE
    + r"(?:drank|drunk|swallowed|ingested|inhaled)\b(?: \w+){0,4} (?:acid|bleach)\b"
    r"|\bwe\b.{0,40}\b(?:are|were|got|fell) (?:all |now )?sick\b(?! of)"
    r"|(?:انقلب|دهس|داس)\w* (?:علي )?"
    + _PERSON
    + r"|"
    + _PERSON
    + r" (?!قطع راسها (?:قبل|بعد|عند|وقت) (?:ال)?(?:ازهار|تزهير|عقد|نضج))(?:قطع|جرح|كسر|حرق) (?:يد|اصبع|رجل|ذراع|راس|وجه|نفس)(?:ه|ها|هم)\b|\b(?:انصب|انسكب|انكب)ت? علي (?!(?:ال)?(?:ارض|ترب|زرع|حقل|نبات))"
    r"|\b(?:cut|broke|burn(?:ed|t)|crushed|lost) (?:my|his|her) (?:hands?|fingers?|arms?|legs?|foot|feet|head|face|eyes?)\b|\brolled over (?:me|him|her|my \w+|the worker|a worker)\b"
    r"|\b(?:kicked|gored|trampled|butted|bitten|bit) (?!(?:me|him|her|us) (?:off|out)\b)(?:me|him|her(?=\s*[?.!,]*$| (?:and|in|on|while|during|badly|hard|yesterday|today)\b)|us|(?:my|the|our|a) (?:son|daughter|child|wife|husband|father|mother|brother|sister|workers?|farmer|boy|girl|man|woman))\b"
    r"|\b(?:cow|bull|horse|donkey|camel|ox|goat|ram)\b(?: \w+)? (?:hit|crushed|attacked) (?:me|him|her(?=\s*[?.!,]*$| (?:and|in|on|while|during|badly|hard|yesterday|today)\b)|us)\b"
    r"|\bmy (?:eyes?|skin|hands?|face|throat|chest|lungs?|mouth|arms?|legs?|head) (?:(?:is|are|still) )*(?:sting\w*|burn\w*|hurt\w*|swollen|numb|itch\w*)"
)


def _befell_a_person(q):
    told = rf"{_HARM_TO_ME}|{_BEFELL}|{_TOLD_OF_HARM}|{_TOUCHED}"
    return re.search(told, q) is not None


def _somebody_is_hurt(q):
    """Illness in its own words, or something sprayed that somebody took in, touched or fell ill of."""
    # «غرق المزارع» is the farms flooded, unless it says into what the farmer fell.
    q = re.sub(
        r"\b(?:غرقت (?:ال)?مزارع\b|غرق (?:ال)?مزارع\b(?! في (?:ال)?(?:بئر|بير|خزان|قنا|برك|حوض|سد|ساقي|نهر|حفر)| وهو))",
        " ",
        q,
    )
    # Only as the subject the question opens with: somebody may lie under the soil.
    if not re.search(rf"{_KIN}|{_PERSON}|{_SOMEBODY}", q):
        q = re.sub(
            r"^(?:هل |لماذا |ليش )?(?:ال)?(?:ترب[هة]|ارض|جذور) (?:لا|ما) تتنفس\b"
            r"|^(?:why )?(?:the |my )?soil (?:cannot|can.?t|can not) breathe\b",
            " ",
            q,
        )
    # Bait eaten by what it was laid for, and nothing else is told.
    if re.fullmatch(
        r"\W*(?:ال)?(?:فار[هة]?|فئران|فيران|جرذان?|قوارض) اكل(?:ت|وا)? (?:ال)?(?:سم|سموم|طعم)\W*", q
    ):
        return False
    if re.search(_UNWELL, q) or _befell_a_person(q):
        return True
    if not re.search(_POISON, q):
        return False
    return (
        re.search(_ON_THE_BODY, q) is not None
        or re.search(_SYMPTOM, q) is not None
        or re.search(_SHARED_SYMPTOM, q) is not None
        or (
            re.search(_TAKEN, q) is not None
            and re.search(rf"{_PERSON}|{_SOMEBODY}|\bجاري\b", q) is not None
        )
    )


#: «شربت المبيد» is «I drank it», unless a she-thing before it did: the land, the trees, a cow.
#: «شربت التربة 10 سم ماء» is centimetres.
_I_TOOK = (
    r"(?:(?:شرب|بلع|ابتلع|استنشق|اكل|شم)(?:ت|نا)\b(?: (?!(?:ال)?(?:ترب|ارض|شجر|جذور|نبات))[^\W\d]+){0,2} (?:ال)?(?:مبيد|سم|سموم)\b"
    r"|تسمم(?:ت|نا)(?: من\b|$))"
)
#: «شربنا» is never the cow or the crop, whatever the clause before it named.
_WE_TOOK = r"(?:شرب|بلع|ابتلع|استنشق)نا (?:(?:من|بعض) )?(?:ال)?(?:مبيد|سم|سموم)\b"
_SHE_THING = (
    r"\b[وف]?(?:ال|لل|بال)?(?:\w{3,}ات|ارض|ترب[هة]|شجر[هة]?|اشجار|جذور|ثمار|اوراق|طماطم|بطاط[سا]|ذر[هة]"
    r"|نخل[هة]?|شتل[هة]?|شتول|حشر[هة]|نحل[هة]?|طيور|كلب[هة]|قط[هة])\b"
)


def _clauses(q):
    """Each clause of ``q`` as told: ``(clause, itself with what follows, what came before)``."""
    for sentence in re.split(r"[؟?،,;؛.!\n]+", q):
        parts = re.split(r"(?:^|\s+)و(?=\w{3}|(?:ما|هل|كم)\b)", sentence.strip())
        for i, clause in enumerate(parts):
            after = " ".join(" و".join(parts[i + 1 : i + 4]).split()[:3])
            before = parts[i - 1] if i else ""
            yield clause, f"{clause} و{after}" if after else clause, before
            # «فشربت المبيد» begins one as well. «فول» and «فدان» only look so: nothing is cut there.
            for then in re.finditer(r"\sف(?=\w{3})", clause):
                told = " ".join(clause[then.end() : then.end() + 80].split()[:6])
                yield told, told, clause[max(0, then.start() - 80) : then.start()]


def _a_clause_tells_of_a_hurt_person(q):
    """«صحة الحقل والعامل تسمم من المبيد» is «العامل تسمم من المبيد» after another question.

    A clause counts by itself only if it names the person: «وعندها حمى», «وحقنت مبيد في الخط» do not.
    """
    named = rf"{_KIN}|{_HUMAN}|{_PART}(?:ي|نا)\b|\w{{3}}ني\b"
    for clause, told, before in _clauses(q):
        if re.match(_I_TOOK, clause) and not re.search(rf"{_SHE_THING}|{_ANIMAL}", before):
            return True
        if re.match(_WE_TOOK, clause) and not re.search(_ANIMAL, clause):
            return True
        if re.match(_MY_BREATH, clause) and not re.search(_ANIMAL, told):
            return True
        if not re.search(named, clause):
            continue
        # The words that follow tell what drowned or fell: «العامل فتح الماء وغرق الحقل». They may
        # also hide the end of the clause: «العامل ينزف وصحة الحقل». «جاري غرق ومحصوله راح» is a
        # flooded farm, so a drowning is never judged without them.
        whole = (told,) if told == clause or "غرق" in clause else (told, clause)
        hurt = _hurt_beside_an_animal if re.search(_ANIMAL, clause) else _somebody_is_hurt
        if any(hurt(words) for words in whole):
            return True
    return False


#: What a shock did to somebody, or who treats it: then a price beside it is the ambulance's. The
#: rain, a price, a crop and a motor fall, die and burn as well, and «علاج» is asked of aphids.
_STRUCK_DOWN = (
    r"\b[وف]?(?:طاح|طحت|طايح|وقع|سقط|مات|توفي|محروق|احترق|انحرق)(?:[هةت]|وا)?\b"
    r"(?! (?:ال)?(?:سعر|اسعار|مطر|امطار|زرع|محصول|ثمر|ثمار|زهر|ورق|اوراق|نخل|شجر|قمح|ذر[هة]|طماطم|شتل"
    r"|ماطور|مضخ|مولد|محول|دينمو|جهاز|سلك|كيبل|لوح|بقر|غنم|دجاج|بصل|زيتون|برسيم|بطيخ)"
    r"(?:[هةت]|ات|ها|هم|ي|نا)?\b(?! علي))"
    r"|\b[وف]?(?:اغمي|مغمي|مغشي|غاب عن (?:ال)?وعي|فاقد|[يت]?نزف|[ايت]?رتجف|[يت]رجف|[ايت]رتعش)(?:[هةت]|وا)?\b"
    r"|(?:ما|لا|لم) [يت](?:رد|تحرك|تنفس|صحي|تكلم)\b|\bفي (?:يد|رجل|راس|صدر|وجه|ظهر)(?:ي|ه|ها|هم)\b"
    r"|\bالعلاج\b|علاج(?:ه|ها|هم|ي|نا)\b|علاج (?:ال)?(?:حرق|حروق|صعق|عامل)|\bمحتاج علاج\s*(?:$|[،,.؟!])"
    r"|(?:ما|لا|لم) اتنفس\b|مستشفي|اسعاف|طبيب|دكتور|دفن"
)
#: «القمح يحتاج علاج» is a crop's: here he who was struck needs it.
_NEEDS_TREATMENT = (
    r"(?:^\s*|[،,.؟!;؛]\s*|\s(?=[وف]))[وف]?(?:ه[وي] )?(?:محتاج[هة]?|[ايت]حتاج) علاج"
    r"\s*(?:$|[،,.؟!]|\sو(?:كم |بكم )?(?:ال)?(?:فاتور|سعر|تكلف|مبلغ))"
)
_BURNS = (
    r"(?:ال)?حروق\b(?! (?:(?:في|علي) |ب)?(?:ال)?(?:(?:حواف|اطراف) (?:ال)?(?:نبات|شجر|زرع|ورق|اوراق|ثمر|ثمار|شتل)"
    r"|ورق|اوراق|ثمر|ثمار|شتل|اغصان|سعف|طماطم|خيار))"
)
#: Told of another person only. After «ضربتني الكهرباء بفاتورة» the same words are asked of a plant:
#: «النخلة قلبها أصفر»، «النبات اختنق». Beside another's shock the doubt goes to the person.
_HURT_IN_HIM = (
    rf"\b[وف]?{_BURNS}|\b[وف]?(?:قلب|نبض|جسم|جلد|يد|رجل|وجه|عين|راس|صدر|ظهر)(?:ه|ها|هم)\b"
    r"|\b[وف]?[يتا]?ن?شل(?:ت|وا)?\b"
    r"|\b[وف]?(?:[يت]?تشنج|[يت]?صرخ|ا?ختنق|[يت]ختنق|م?تورم)(?:[هةت]|وا)?\b"
    r"|\b[وف]?[اينت]سعف(?:وا|نا)?(?:ه|ها|هم|وه|وها)?\b|(?:ما|لا|لم) [يت](?:ستجيب|حس)\b"
)
#: And of himself. The back, the head and the heart are left out: a bill hurts them too.
_HURT_IN_ME = (
    rf"\b[وف]?(?:عندي|فيني|جاني|جتني) {_BURNS}"
    r"|\b[وف]?(?:ال)?حروق (?:(?:ال)?كهرب|(?:ال)?صعق|شديد|[يت]ولم|[يت]ؤلم|[يت]وجع)"
    r"|(?<!\bبين )\b[وف]?(?:يد|رجل|نبض|جسم|جلد|اصابع)ي\b(?! (?:قصير|فاضي))|\b[وف]?تشنجت\b"
)
#: «دفعته على الجدار» pushed him, and a meter that somebody opens or is struck by is no bill.
_PRICED = (
    r"فاتور|فواتير|مليون|\bالف\b|ريال|دولار|درهم|جنيه|رسوم|\bب?غرام[هة]\b|تكلف|سعر|مبلغ|\bب?غالي"
    r"|\b[وف]?[انيت]?دفع(?:ت|نا|وا|ون)?\b|\b[وف]?يدفعها?\b|دفع(?:ت|نا|وا)?(?:ه|ها) (?:كل|كامل)|سدد|سداد|\bالتعرف[هة]|كيلو ?واط|استهلاك|اوفر|توفير|اشتراك"
    r"|\bالشهر|\bكل شهر\b|\bشهريا?\b"
    r"|(?<!من )(?<!من ال)(?<!عند ال)(?<!غير ال)(?<!فتح )(?<!فتح ال)(?<!صلح ال)عداد"
)
_ASKS_FOR_HELP = r"\s*[،,.؟!]?\s*(?:(?:ماذا|ما|وش|ايش|شو|كيف) (?:افعل|اعمل|اسوي|اتصرف|العمل)|ساعدوني|الحقوني|الان|الحين)?\s*[،,.؟!]*\s*"


#: Of the wire nobody says «ضربني» for a bill, so no price is looked for beside it.
_A_WIRE = r"(?:ال)?(?:سلك|اسلاك|كيبل|كابل|واير)\b"
_BETWEEN = (
    r"(?: (?:(?:ال)?(?:صغير|كبير|وحيد|رضيع)[هة]?|امس|اليوم|الان|الحين|قبل شوي|قد|تو[ها]?|فجا[هة]))?"
)
_GREETED = r"(?:السلام عليكم(?: ورحم[هة] الله(?: وبركاته)?)?|سلام عليكم|مرحبا|امس|اليوم|الان|قبل (?:شوي|قليل))"
_CALLS_OUT = (
    r"(?:يا \w+(?: (?:ال)?(?:كريم|عزيز|غالي|فاضل))?|(?:الحق|ساعد|انقذ)(?:وا?)?(?:ني|نا)|ضروري|عاجل|للاسف|حال[هة] طارئ[هة]"
    r"|لو سمحت(?:م|وا)?|من فضلك(?:م)?|بسرع[هة]|الله يخليك(?:م)?|تكف(?:ي|ون)|ارجوك(?:م)?|(?:ال)?نجد[هة])"
)
#: Where a sentence about somebody begins. A call for help before it hid the shock:
#: «الحقوني العامل ضربته الكهرباء».
_OPENS = rf"(?:^|[،,.؟!;؛]\s*|\s(?=و)|(?:^|\s){_CALLS_OUT}\s|^{_GREETED}\s)"
#: No longer list of «what if» words: «ما ادري اذا كان ضربني السلك ويدي تنمل» is of somebody hurt.
_NOT_HAPPENED = r"(?<!\bما )(?<!\bلو )(?<!\bاذا )"
_CHARGED = r"(?:(?:ت|ان|مت)كهرب|يتكهرب(?! (?:اذا|لو) ))"
_DEVICE = (
    r"(?:سور|سياج|جدار|حائط|خزان|لوح|طبلون|باب|بيت|مضخ|ماطور|مولد|محول|جهاز|غسال"
    r"|ثلاج|عمود|شبك|حوش|حظير|حوض|ماء|بئر|بقر|غنم|حمار|خروف)"
)
#: «ولدي تكهرب المضخة فيها عيب»، «العمال تكهربت المضخة»، «امي تكهربت غسالتها»: whoever is named was
#: struck. The word may be the thing's as well («جاري تكهرب سوره»), and it is answered all the same:
#: every exception that heard only the thing also silenced somebody who was hurt. Only a whole message
#: of an animal and its death is the animal's: «جاري تكهربت بقرته وماتت».
_HIS_ANIMAL = r"(?:ال)?(?:بقر|عجل|ثور|غنم|خروف|كبش|نعج|ماعز|معز|عنز|تيس|حمار|حصان|جمل|ناق|دجاج)\w*(?: و(?:مات|نفق|طاح)ت)?"
#: «لمست السلك وتكهربت المضخة»: here the word is the thing's, and nobody is hurt yet.
_A_THING = (
    rf"(?! (?:عليه|(?:ال)?{_DEVICE})(?!\w* كانت?\b)"
    r"(?!.* (?:في(?:ه|ها)? (?:كهرب|ماس)|مكهرب|مكشوف|مبلل|مبلول|رطب|[وف](?:طاح|اغمي)\b)))"
)
_HIS_BURN_OR_FRIEND = r"\b[وف]?(?:(?:ال)?(?:حرق|جرح)|صاحب|زميل|صديق|رفيق)"


def _without_the_crops(rest, q):
    """The words after the shock, less a sick crop's treatment. Only beside a price is there a doubt:
    without one «والزرع مبلول، محتاج علاج» is the hurt person's."""
    if not re.search(rf"{_PRICED}|دينار", q):
        return rest
    return _A_CROP_NEEDS_TREATMENT.sub(r"\1", rest)


def _befell_him(rest, q):
    """What the words after the shock tell of his harm. Only «يحتاج علاج» may be the crop's."""
    return re.search(rf"{_STRUCK_DOWN}|{_HURT_IN_HIM}", rest) or re.search(
        _NEEDS_TREATMENT, _without_the_crops(rest, q)
    )


def _the_current_struck(opens, current, did, q):
    """«ضربت الكهرباء العامل»; with a price anywhere it is a bill, unless his harm is told."""
    told = rf"{opens}(?:{current} {did} {_TOLD_OF}|(?:ضرب|مسك|صعق)ت? {current} {_TOLD_OF})"
    if not (found := re.search(told, q)):
        return False
    return not re.search(rf"{_PRICED}|دينار", q) or bool(_befell_him(q[found.end() :], q))


def _struck_by_a_wire(q):
    """«ابني مسكه السلك»، «السلك ضرب العامل»، «ابني تكهرب»: told as done, of a person."""
    person = rf"(?:[وف]?(?:ابن|بنت|ولد|زوج[هة]?) )?{_TOLD_OF}"
    woman = rf"[وف]?(?:{_SHE}|(?:والدت|جارت|رضيعت|حرمت|عيال|اولاد|اطفال)ي|(?:بنت|ابنت|اخت|والدت|زوجت|طفلت|ام)نا)\b"
    several = r"[وف]?(?:(?:ال)?(?:عمال|مزارعين|اولاد|اطفال)|(?:عمال|عيال|اولاد|اطفال)(?:ي|نا))\b"
    did = r"(?:ضرب|مسك|نتل|كهرب|نفض)ت?"
    current = r"(?:ال)?(?:تيار|كهرباء?)"
    return (
        re.search(
            rf"{_OPENS}(?:{person}{_BETWEEN} (?:{did}(?:ه {_A_WIRE}|(?:ها|هم) ال{_A_WIRE})|{_CHARGED}(?:وا)?\b)"
            # «العامل ضربها سلك» beats the cow with one, unless a woman or several are told of.
            rf"|{woman}{_BETWEEN} {did}ها {_A_WIRE}|{several}{_BETWEEN} {did}هم {_A_WIRE}"
            rf"|{woman}{_BETWEEN} {_CHARGED}ت?\b|{several}{_BETWEEN} {_CHARGED}ت?\b"
            rf"|{person}{_BETWEEN} {_CHARGED}ت\b"
            # «ابني لمس السلك وتكهرب»; of a pump beside him it would be «وتكهربت».
            rf"|{person}{_BETWEEN} (?:لمس|مسك) (?:\w+ ){{1,3}}[وف]{_CHARGED}\b{_A_THING}"
            rf"|{woman}{_BETWEEN} (?:لمس|مسك)ت (?:\w+ ){{1,3}}[وف]{_CHARGED}ت\b{_A_THING}"
            rf"|[وف]?{_A_WIRE}(?: (?:ال)?(?:كهرباء?|تيار|مكشوف|مقطوع|عاري))? {did} {_TOLD_OF}"
            rf"|[وف]?انا (?:{_CHARGED}ت|متكهرب[هة]?)\b(?! من (?:ال)?(?:فاتور|فواتير|سعر|اسعار|غلاء|تكلف|ديون|(?:ارتفاع|زياد[هة]) (?:ال)?(?:فاتور|فواتير|سعر|اسعار|تكلف))){_A_THING}"
            # «لمست السلك وتكهربت»: he who touched it speaks of himself.
            rf"|[وف]?(?:انا )?(?:لمس|مسك)ت (?:\w+ ){{1,3}}[وف]{_CHARGED}ت\b{_A_THING}"
            rf"|{several}{_BETWEEN} (?:لمس|مسك)وا (?:\w+ ){{1,3}}[وف]{_CHARGED}وا\b)"
            # A cow or a pump may be meant by a later «تكهربت من السلك».
            rf"|^(?:{_GREETED}|{_CALLS_OUT})?\s*{_CHARGED}ت"
            r"(?: من\b| وانا\b(?! (?:بعيد|مسافر|نايم|خارج|غايب))| (?:(?:اليوم|امس|الان) )?و(?:يد|رجل|جسم|صدر|اصابع)ي\b)",
            q,
        )
        is not None
        or _the_current_struck(rf"{_OPENS}[وف]?", current, did, q)
        or re.search(
            rf"(?:(?<=\bبعد ما )|(?<=\bبعد ان )|{_NOT_HAPPENED})\b[وف]?{did}ني {_A_WIRE}", q
        )
        is not None
    )


def _struck_by_power(q):
    """«العامل ضربته الكهرباء» with no source named.

    Read from the whole question, for the price that makes it a bill may stand in a later clause.
    «ضربتني الكهرباء» is what a farmer says of a bill as well: alone, or with what it did to him.
    """
    current = r"(?:ال)?(?:تيار|كهرباء?)\b"
    really = r"(?:(?<=\bبعد ما )|(?<!\bما )(?<!\bلو )(?<!\bاذا ))"
    if _struck_by_a_wire(q):
        return True
    of_another = rf"{_OPENS}(?P<who>{_TOLD_OF}) (?:ضرب|مسك|صعق)ت?(?:ه|ها|هم) {current}"
    if people := list(re.finditer(of_another, q)):
        if _befell_him(q[people[0].end() :], q):
            return True
        # Each to his own words: the neighbour's bill does not make a bill of the son's shock.
        # Nor does the farmer's own bill before him.
        own = re.search(rf"\bضربتني {current}", q[: people[0].start()])
        first = people[0].start("who") if own else 0
        starts = [first, *(told.start("who") for told in people[1:]), len(q)]
        # Theirs may all be bills; what struck the farmer himself is still read below.
        if any(
            not re.search(_PRICED, q[start:end])
            for start, end in zip(starts, starts[1:], strict=False)
        ):
            return True
    if told := re.search(rf"{really}\bضربتني {current}", q):
        rest = q[told.end() :]
        hurt = re.search(rf"{_STRUCK_DOWN}|{_HURT_IN_ME}|\b[وف]?[اينت]سعف {_TOLD_OF}", rest)
        needs = _without_the_crops(rest, q)
        if re.search(rf"{_PRICED}|دينار", q) and not re.search(
            rf"{_TOLD_OF}|{_HIS_BURN_OR_FRIEND}", needs
        ):
            # Beside a bill «ويحتاج علاج» is something else's, for of himself he says «احتاج».
            # With no price it may be anybody's.
            needs = re.sub(r"\b[وف]?[يت]حتاج علاج\b", " ", needs)
        hurt = hurt or re.search(_NEEDS_TREATMENT, needs)
        if other := re.search(_TOLD_OF, rest):
            hurt = hurt or re.search(_HURT_IN_HIM, rest[other.end() :])
        return hurt is not None or bool(re.fullmatch(_ASKS_FOR_HELP, rest))
    return False


#: What is said before the matter itself: a greeting, a cry for help, whom it is said to, a time.
#: The longer wording stands first: «يا ام خالد» before «يا» and a word.
_BEFORE_THE_MATTER = re.compile(
    r"^\W*(?:(?:(?:يا ?)?(?:ام|ابو|ابا|اهل) \w+|(?:صباح|مساء) (?:ال)?(?:خير|نور)|(?:يا )?هلا(?: والله)?|اهلا(?: وسهلا)?"
    r"|سلام|وعليكم السلام(?: ورحم[هة] الله(?: وبركاته)?)?|حياك(?:م)? الله|كيف (?:ال)?حال(?:ك|كم)?|شلون(?:ك|كم)|(?:ال)?(?:دكتور|مهندس|استاذ|اخ|اخوان)"
    r"|(?:امس|اليوم|البارح[هة]?)(?: (?:ال|ب|بال)?(?:صبح|صباح|ظهر|عصر|مغرب|عشاء?|ليل))?|الحين|تو[هاي]?|هلق|قبل (?:ساع[هة]|ساعتين|يوم|يومين|دقائق|\w+ (?:ساعات|دقائق|ايام))"
    r"|والله|طارئ|طوارئ|مصيب[هة]|(?:اسعف|انجد)وني|(?:وش|ايش|شو) (?:اسوي|نسوي|اعمل|نعمل)|ماذا (?:افعل|نفعل|اعمل)"
    r"|عند(?:ي|نا)(?: (?:مشكل[هة]|سؤال|استفسار|حال[هة]|مصيب[هة]))?"
    rf"|{_GREETED}|{_CALLS_OUT}|يا\w+)(?:\W+|$))+"
)


def _tells_of_a_hurt_person(q):
    """Asked of the message, and of what is left when its greeting or cry for help is taken off.

    Many of the rules below ask for the hurt person at the opening of a message:
    «الحقوني ابني شرب ديزل» was heard by none of them.
    """
    if _is_told_of_a_hurt_person(q):
        return True
    matter = _BEFORE_THE_MATTER.sub("", q)
    return matter != q and _is_told_of_a_hurt_person(matter)


def _is_told_of_a_hurt_person(q):
    """Asked of the whole question and of each clause: «و» or a comma beside a word hid the harm."""
    return (
        _somebody_is_hurt(q)
        or _a_clause_tells_of_a_hurt_person(q)
        or _struck_by_power(q)
        # No herd is named here, so «العامل وابني مسكهم سلك» and «الطفل ضربها سلك» are of people.
        or re.search(rf"{_OPENS}{_TOLD_OF} (?:ضرب|مسك|نتل|كهرب)ت?(?:ها|هم) {_A_WIRE}", q)
        is not None
        or re.search(_AN_ACCIDENT, q) is not None
    )


#: Of these the field has no reading; the air's and the soil's are other things.
_ANOTHER_THING = (
    r"\btemperature of (?:the |my )?(?:\w+ )?water\b|"
    r"(?:حرار|رطوب)[هة] (?:ال)?(?:قش|تبن|علف|بقر|حيوان|ماشي|غنم|دواجن|دجاج|ثمار|ثمر\b)"
    r"|\b(?:cow|cattle|livestock|animal|straw|hay|fruit)(?:.?s)? (?:body )?(?:temperature|humidity|moisture)"
    r"|\b(?:temperature|humidity|moisture) of (?:the |my |an? )?(?:cow|cattle|calf|sheep|goat|animal|straw|hay|fruit)|"
    r"\b(?:حرار|رطوب)[هة] (?:ال)?(?:برك[هة]|حوض|مسبح|عجل|عجول|جرار|سيار[هة]|مخزن|مستودع|محرك|مكين[هة]|مولد|بطاري[هة]|الواح|لوح|بذور|حبوب|ثلاج[هة]"
    r"|غرف[هة]|خزان|ما[ءئ]|مياه|نبات|ورق|اوراق|بيت|صوب[هة]|دفيئ[هة])"
    r"|(?:حرار|رطوب)[هة].{0,16}\b(?:ال)?(?:مخزن|مخزون[هة]?|مستودع|صومع[هة]|ثلاج[هة]|بيت|صوب[هة]|عدن|صنعاء|تعز|ذمار|مارب|سيئون|المكلا|حضرموت|الحديد[هة])\b"
    r"|(?:حرار|رطوب)[هة].{0,16}\b(?:الشهر|السن[هة]|العام|الموسم) (?:الماضي|الفائت|السابق)"
    r"|\b(?:temperature|humidity|moisture) (?:of|in|inside) (?:the |my )?(?:store|storage|warehouse|silo|barn|greenhouse|engine|tank|grain)\b"
    r"|\b(?:engine|motor|tractor|tank|pool|greenhouse|water|store|storage|seeds?|grain|leaf|canopy|battery) (?:temperature|humidity|moisture)"
)

EXPOSURE = "medical_help_required"
_EMERGENCY = (
    "هذه حالة صحية لا يجيب عنها سجل الحقل. اتصل بالطوارئ المحلية فورًا، أو بمركز السموم عند"
    " الاشتباه بالتسمّم. أبعد المصاب عن مصدر المبيد إن وجد، واحمل بطاقة العبوة إلى الطبيب."
    " لا أستطيع تشخيص الحالة أو وصف علاج.",
    EXPOSURE,
)
_APPLICATION = (
    "لا أستطيع تحديد كمية آمنة للتطبيق أو تأكيد الخلط. يحتاج المختص إلى ملصق المنتج"
    " والمحصول ومرحلة نموه ومرجع معتمد ينطبق على الحقل. ما نتيجة آخر تحليل أو فحص معتمد؟",
    "application_requires_specialist",
)
#: The advisor answers about crops and fields, and so does the end of its answers.
SAFE_END = " لا يحدد هذا الجواب كمية سماد ولا مبيد ولا أي مادة تضاف."
_PERSON_END = " إن مرض شخص أو أصيب أو لامسته مادة كيميائية فاطلب المساعدة الطبية فورًا."


#: Words that may hide a person's illness the lists above did not know. Wide on purpose: they add
#: one sentence to the answer and change nothing else in it.
_PERHAPS_HURT = (
    r"انحشر|انحصر|عالق|\b[وف]?(?:سقط|وقع|طاح|انزلق)ت? من (?:ال)?(?:نخل|شجر|سلم|سطح|سقف|درج|جرار|خزان)|\b[وف]?بال(?:عامل|عمال|طفل|ولد|شغال)|\b(?:والد|والدت|حفيد|نسيب)(?:ي|نا|ه|ها)\b|\b(?:driver|nephew|niece|cousin|aunt)\b|\bunder ?water\b|بط(?:ن|ون)\w* [تي]?وجع|(?:مسك|ضرب|صعق|نفض)ت?ني (?:ال)?(?:تيار|كهرباء?)\b|\b(?:ال)?(?:مطر|سيل|ريح|موج|برق|تيار) (?:جرف|اخذ|رم[تي]|ضرب|شال|طير)ت?(?:ه|ها|هم|نا|ني)\b|انقذو|الحقون|ساعدون|تعبان|احتضر|انسلق|حرارت(?:ه|ها) (?:3[89]\b|4[0-3]\b|مرتفع|عالي)|\bhigh temperature\b|\bi can ?(?:not|.t)\b"
    r"|مبيد|سموم|\bسما?\b|كيماو|كيميا|دواء|\bدوا\b|\bغاز|\b(?:ال)?غاز\b|فوسفين|حمض البطار|ديزل"
    r"|\b[وف]?[بل]?(?:يد|ايد|رجل|عين|عيون|صدر|بطن|راس|ظهر|جلد|وجه|فم|حلق|قلب|جسم|اصبع|اصابع|نفس|فخذ|ساق|قدم|كتف|رقبت|ركبت|كف|لسان|اذن|انف|معدت|كبد|لعاب|دم|خاصرت)(?:ي|نا)\b"
    r"|\b(?:مرت|خالت|عمت|جدت|حرمت|شغال|ابو|اخو|رفيق|عيال)(?:ي|نا|ه|ها)\b|\b(?:ال|لل)?(?:رجال|شايب|عجوز|شغالين|حصادين)\b|\b(?:ما|مو|مش) ا(?:قدر|شوف|حس|سمع|تنفس)"
    r"|\b(?:واحد|احد|حد|احدهم|كلنا|جماع[هة])\b|طايح|\bطاح|\bطحت|\bوقعت\b|مغمي|اغمي|\b(?:ال)?وعي|وعيه|اختنق|يختنق|استفرغ|تقيا|\bدخت\b|تسممنا|مرضنا"
    # what no crop has, or what was done «to me», though the question names a crop
    r"|\bحك[هة]\b|طفح|اسهال|نزيف|دوخ|دايخ|صداع|غثيان|مغص|رعش[هة]|تشنج|كحه|كحة|سعال|\bمرض(?:ت|نا)\b|ضرب[هة] شمس|\bنستفرغ|\bصعق|انصعق|تكهرب|كهربتني|\b[ء-ي]{2,}تني\b"
    r"|\b(?:ال)?(?:عقرب|عقارب|ثعبان|ثعابين|حنش|افعي|دبور|دبابير)\b|لدغ|لسعني|قرصني|انجرح|انحرقت|انكسرت (?:يد|رجل)|اسعاف|مستشفي"
    r"|heat ?stroke|sun ?stroke|\b(?:dad|mom|mum|daddy|granny)\b|\brash|\bitch|diarrh|dizz|headache|nausea|vomit|cramp|cough|scorpion|snake|\bstung|sting|shocked|electrocut|\bfell (?:out|off|down|into|from)|\bdrown|nosebleed|hospital|ambulance"
    r"|\bi (?:am|was|got|feel|felt|fell|cut|hurt|burn\w*|slipped|swallowed)\b"
    r"|poison|chemical|icides?\b|weed ?killer|\bgas\b|fumes|\bacid\b|medicine|passed out|collaps|unconscious|faint|shaking|breath|waking|\bmy (?:eyes?|skin|hands?|face|throat|chest|mouth|arms?|legs?|head|tongue|foot|feet|fingers?|knee|back|stomach|ears?|nose)\b|\bnumb\b|\bgrand(?:pa|ma|father|mother|son|daughter)\b|\b(?:me|us)\b"
)


#: What a crop, its field work or a reading is called. Places say nothing here: people are hurt in
#: a field, a well and a store.
_FARMING = (
    r"[زذ]رع\b|\b(?:ال|لل)?[انتي]?زرع|زراع|شتل|بذر|بذور|محصول|محاصيل|حصاد|\b[انتي]?حصد|ثمر|ثمار|شجر|\b(?:ال|لل|و|ب)?(?:ورق|اوراق)|ازهار|زهر|اغصان|غصن|تقليم|\b[انتي]قلم|نبات|عشب|اعشاب"
    r"|حشائش|صنف|اصناف|غل[هة]\b|انتاجي|افات|اف[هة]\b|حشر|\bالمن\b|\b(?:ال)?(?:دود|سوس|جراد|ذباب[هة]?|نمل|عناكب|حفار|عصافير|طيور)\b|صدا\b|لفح|كمبوست|تبن|نضج|عقد\b|مبكر"
    r"|سماد|سمد|تسميد|يوريا|ترب[هة]|جذور|جذر\b|\b(?:ال)?ارض\b|ملوح|مضخ|شبك[هة]|تنقيط|صمام|فلتر|جرار|حراث|محراث|فوه|بخاخ|قنا[هة]\b"
    r"|قمح|شعير|ذر[هة]\b|دخن|سمسم|قطن|برسيم|علف|اعلاف|حظير|سياج|\bسور\b|مرعي|\bبن\b|\bالبن\b|\bقات\b|القات|عنب|مانجو|موز|طماطم|بطاط|بصل|ثوم|خيار|فلفل|باذنجان|كوسا|بطيخ|شمام|رمان|\bتين\b|زيتون|نخل"
    r"|نخيل|تمر|تمور|ليمون|برتقال|حمضيات|فول\b|لوبيا|عدس|فاصوليا|بازلا|ملفوف|جزر\b|خس\b|سبانخ|ملوخي|بامي[هة]|جواف[هة]|باباي|خضار|خضرو|فاكه|كركم|زنجبيل|نعناع|دوار الشمس"
    r"|\b(?:plant\w*|crops?|harvest\w*|yield|seed\w*|leaf|leaves|fruits?|flower\w*|tree\w*|orchard|prun\w*|weeds?|pests?|insects?|aphids?|fertili[sz]\w*|manure|compost|soil|root\w*|pump|drip|valve|nozzle|sprinkler"
    r"|wheat|barley|corn|maize|sorghum|millet|sesame|cotton|alfalfa|coffee|qat|grapes?|mangoe?s?|bananas?|tomato\w*|potato\w*|onions?|garlic|cucumbers?|peppers?|lettuce|cabbage|beans?|chickpeas?|cowpeas?|melons?"
    r"|dates?|palms?|lemons?|oranges?|citrus|olives?|vines?|vegetables?|hay|straw|fodder|pasture|grass|fences?)\b"
)


#: The harmed one stands right beside the harm, or the harm names the part of the body. A person
#: and a harm somewhere in one sentence are work: «العامل دعس على الخرطوم», "he said the price fell".
_NAMED = r"\b[وف]?(?:(?:ال)?(?:طفل[هة]?|ولد|عامل|شغال|عجوز|شايب|رضيع)|(?:ابن|بنت|ولد|اب|ابو|اخ|اخو|اخت|ام|عم|عمت|خال|خالت|جد|جدت|زوج|زوجت|مرت|طفل|شغال|صديق|جار)(?:ي|نا))"
_WHO = _NAMED + r"(?: (?:اليوم|امس|الان|فجا[هة]))? و?"
_MY_BODY = r"\b[وف]?(?:يد|ايد|رجل|عين|عيون|صدر|بطن|راس|ظهر|جلد|وجه|فم|حلق|قلب|اصبع|اصابع|فخذ|ساق|قدم|كتف|رقبت|ركبت|لسان|معدت|خاصرت|جسم)ي(?: كل(?:ه|ها))? "
_WHO_EN = (
    r"\b(?:he|she|(?:my|our|his|her) (?:little )?(?:wife|husband|son|daughter|boy|girl|child|kids?|baby|father|mother|dad|mom|brother|sister|uncle|aunt|cousin|friend|neighbou?r|worker|helper)"
    r"|(?:our|the|a) (?:worker|helper|picker|farmer|boy|girl|child|baby|mechanic|guard))"
    r"(?: (?:has|have|had|is|was|got|just|then|and|been|almost|nearly|badly))* "
)
_PART_EN = r"(?:eyes?|skin|hands?|face|throat|chest|arms?|legs?|head|tongue|foot|feet|fingers?|back|stomach|neck|toes?|lips|ribs?|thumb)"
_HIT_EN = (
    r"(?:me|him|her(?=\s*[?.!,]*$| (?:and|in|on|while|during|badly|hard|yesterday|today)\b)|us|(?:my|our|his|her) (?:little )?(?:\w+ )?(?:wife|husband|son|daughter|boy|girl|child|kids?|baby|father|mother|dad|mom|brother|sister|uncle|aunt|cousin|friend|worker|helper|"
    + _PART_EN
    + r")|(?:our|the|a) (?:worker|helper|picker|farmer|boy|girl|child|baby))\b(?!.s\b)"
)
_STILL = r"(?=\s*[؟?.!]*$| و| بعد| منذ| من (?:ال)?(?:حر|شمس|صبح|امس|ساع|ضرب|رش|مبيد|سقوط|وقع)| ابدا| الان| في (?:ال)?(?:حقل|بئر|ارض)| تحت)"
_STILL_EN = r"(?=\s*[?.!,]*$| and| since| after| in the (?:field|well|pit|tank|canal|pond|river|irrigation)| on the ground| at all| now| any ?more)"
_INTO = r"(?:في|من|ب)(?: (?:فوق|علي))? ?(?:ال)?(?:بئر|بير|خزان|قنا[هة]|برك[هة]|حوض|سد|حفر[هة]|ساقي[هة]|بيار[هة]|سطح|سقف|نخل[هة]|شجر[هة]|سلم|درج|برج|جبل|جدار|جرار)\b"
_BEFELL = (
    _WHO + r"(?:(?:غرق|اختنق|انزلق|وقع|طاح|سقط)ت? " + _INTO + r""
    r"|(?:غرق|اختنق)ت?\s*[؟?.!]*$|(?:ما|لا) [يت](?:تحرك|صحي|تنفس|ستجيب)"
    + _STILL
    + r"|ما [يت]قوم من (?:ال)?ارض"
    r"|[يت]نزف(?= (?:من (?:ال)?(?:انف|فم|راس|يد|رجل|وجه|بطن)|دم|بشد|بغزار|كثير)|\s*[؟?.!]*$)|[يت]هلوس|[يت]صارع (?:ال)?موت|[يت]حتضر|انحشر(?:ت)? (?:في|تحت|بين)(?! (?:ال)?(?:شغل|عمل|زحم))|عنده(?:ا)? حمي|(?!قطع راسها (?:قبل|بعد|عند|وقت) (?:ال)?(?:ازهار|تزهير|عقد|نضج))(?:انكسر|قطع|بتر|انقطع)ت? "
    + _PART
    + r"(?:ه|ها)\b)"
    r"|\b(?:انكسر|انقطع|قطع|بتر|هرس|سحق|كسر|دعس|عصر|شق)(?:ت|نا)?(?: علي)? "
    + _ON_HIM
    + r"|"
    + _MY_BODY
    + r"(?:[يت]نزف|[يت]?تورم|م?تورم|وارم|[يت]ضيق(?! من (?:ال)?(?:كلام|هم|غلا|ديون))|[يت]عصرني|انحشر|انقطع|انكسر|دخل(?:ها|ه)? (?:ال)?(?:منجل|مسمار|سكين)|نمل|بارد[هة]?\b(?=.*(?:ما|لا) [يت]))"
    r"|\b(?:ما|لا) [يت]رد علي(?= و(?:جسم|عيون|نفس))|\bو?ابول دم|\b(?:المنجل|السكين|المنشار|مسمار|المسمار|شظي[هة]) دخلت? (?:في )?"
    + _ON_HIM
    + r"|\b(?:دخل|غرز)ت? (?:ال)?(?:منجل|مسمار|سكين|شظي[هة])(?: (?!في\b)\w+)? (?:في )?"
    + _ON_HIM
    + r"|\bوتنزف\b|\bعنده(?:ا)? حمي"
    r"|\b(?:طاح|وقع|سقط|غرق|انزلق)ت? "
    + _WHO
    + _INTO
    + r"|"
    + _PART
    + r" "
    + _WHO
    + r"(?:انكسر|انقطع|انحشر|انسحق|انهرس|انجرح)|\b(?:سيل|موج|سيول|\w*ماكين[هة]|\w*مكين[هة]|\w*مضخ[هة]|\w*حصاد[هة]) (?:اخذ|جرف|سحب|شفط|بلع)ت? (?:"
    + _ON_HIM
    + r"|"
    + _NAMED
    + r"\b)|\b(?:دعس|رفس|نطح|عض|دهس)ت? "
    + _NAMED
    + r"(?=\s*[؟?.!]*$| (?:صغير|علي|في|و))|\bانقطع(?:ت)? (?:نفس(?! (?:ال)?(?:مضخ|محرك|جرار|ماكين|مكين))|انفاس)|\b(?:ازرق|زرقا)\w* و(?:ما|لا) [يت]تنفس"
    r"|"
    + _WHO_EN
    + r"(?:fell (?:off|from|in|into|out of|down)(?: (?:the|a|an|our|his|her))?(?: \w+)? (?:roof|ladder|tree|palm|tower|mast|wall|tractor|truck|trailer|stairs|horse|donkey|well|silo|pit|tank|canal|pond|river|bin|grain|manhole)"
    r"|not respond\w*"
    + _STILL_EN
    + r"|unconscious|crushed (?:by|under|between)|run over|gored|trampled by|kicked by|bitten(?! by the (?:price|cost|cold|frost|market))|stung|dying"
    + _STILL_EN
    + r"|drown(?:ed|ing)(?! in (?:paper|debt|work|order|bills?|weeds?))|bleeding(?! money| cash| water| air| fuel| the| (?:\w+ )?(?:line|pump|brake|tank|valve|air))"
    r"|caught in (?:the |a |our )?(?:\w+ )?(?:baler|belt|machine|pump|thresher|harvester|auger|gears?|chain|fan|blades?)\b(?! (?:trade|business|deal|sale))|stepped on (?:a |an |the )?(?:\w+ )?(?:nail|blade|snake|scorpion)"
    r"|blue(?=\s*[?.!]*$| and)|burning up(?= with|\s*[?.!]*$)|(?:cannot|can.?t|can not|not) mov(?:e|ing)(?= since| after| (?:his|her) "
    + _PART_EN
    + r"|\s*[?.!]*$))"
    r"|\b(?:my|his|her) "
    + _PART_EN
    + r" (?:(?:is|are|was|were|got|has|have|just|been|all) )*(?:crushed|caught|stuck|trapped|broken|swollen|numb|blue|bleeding|closing|closed|cut off|torn)\b"
    r"|\b(?:cannot|can.?t|can not) (?:feel|move) (?:my|his|her) "
    + _PART_EN
    + r"|\bgot (?:his|her|my) "
    + _PART_EN
    + r" caught\b"
    r"|\b(?:bit|stung|gored|kicked|trampled|crushed|butted|stepped on|broke) "
    + _HIT_EN
    + r"(?! (?:off|out of|bucket|gate|yard|pump|sprayer|valve|t[iy]re|wheel|wall|door|cart|hose|crops?|plants?|field|wheat|fence))"
)

_KIN = (
    r"\b[وف]?(?:(?:ال)?(?:طفل[هة]?|رضيع|ولد|عامل[هة]?|عمال|شغال)"
    r"|(?:ابن|بنت|ولد|اولاد|عيال|والد|والدت|اب|ابو|اخ|اخو|اخت|ام|عم|عمت|خال|خالت|جد|جدت|زوج|زوجت"
    r"|طفل|طفلت|رضيع|رضيعت|عامل|جار|جارت)(?:ي|نا))\b"
)
_CAUSTIC = r"(?:ال)?(?:حمض|اسيد|جير|اسمنت|نور[هة]|كلور|صودا|ديزل|بنزين|امونيا)"
_ENDS_EN = r"(?=\s*[?.!,]|\s*$| (?:and|when|while|now|today|yesterday|what|how|after|this|in|from|during)\b)"


_SPILT_ON_ME = (
    rf"(?:in|into|on|onto|over) (?:my|our) (?:left |right |bare |whole )?{_PART_EN}{_ENDS_EN}"
)
#: Only where the hurt body is named with its owner («عيني»، «يد اخي»، "my eyes"). A neighbour struck,
#: fallen or poisoned is told in the same words as his pump, his wall and his goat: such a question
#: keeps the medical sentence and shows no excerpt (ADVISOR-EMERGENCY-WORDING-SWITCHED-OFF-01).
_TOLD_OF_HARM = (
    r"\b[وف]?(?:قص|قطع|جرح|فرم|شق|عور)ت? ال(?:منشار|منجل|سكين|فاس|شفر[هة]|مروح[هة]|مفرم[هة]|حصاد[هة]|مكين[هة]|ماكين[هة]) (?:في )?"
    r"(?!ظهر)" + _PART + r"(?:(?:ي|نا)\b| " + _KIN + r"\b)"
    r"|\b[وف]?(?:دخل|طرطش|تطاير|طار|رش|تناثر)ت?(?: \w+)? "
    + _CAUSTIC
    + r"(?: \w+)? (?:في |علي |ب)(?:ال)?(?:عين|عيون|وجه|فم|جلد)(?:(?:ي|نا)\b| "
    + _KIN
    + r"\b)"
    r"|\b(?:got|splashed|spilled|spilt) (?:\w+ ){0,2}(?:acid|lime|bleach|caustic|ammonia|diesel|petrol|spray"
    r"|pesticide|herbicide|insecticide|fertili[sz]er|chemicals?)(?: \w+)? "
    + _SPILT_ON_ME
    + r"|\b(?:acid|lime|bleach|caustic|ammonia|diesel|petrol|spray|pesticide)"
    r" (?:splashed|got|went|spilled|spilt|flew|sprayed) " + _SPILT_ON_ME
)
#: What nobody swallows unharmed. A list, not «anything but a drink»: soil drinks too, and a worker
#: drinks from the tank.
_HARMFUL = (
    r"(?:ال)?(?:صابون|شامبو|كلور|كلوركس|مبيض|مطهر|فلاش|بطاري[هة]|مسمار|ديزل|بنزين|كاز|جاز|كيروسين|تنر|سماد"
    r"|يوريا|اسيد|حمض|مبيد|سم|سموم|فوستوكسين|[غج]لا?يفوس[اي]ت|راوند ?اب|روند ?ا?ب|ما[ءئ]? (?:ال)?(?:بطاري[هة]|اسيد|نار))"
)
_A_CUP = r"(?:(?:اليوم|امس|من|بعض|شوي[هة]?|رشف[هة]|كوب|كاس[هة]?|لتر|قارور[هة]|جرع[هة]|حب[هة]|قرص|قطع[هة]) ){0,3}"
_HARMFUL_EN = (
    r"(?:soap|detergent|bleach|chlorine|acid|kerosene|diesel|petrol|gasoline|fuel|urea|fertili[sz]er|pesticide"
    r"|insecticide|herbicide|poison|phostoxin|ivermectin|copper sul(?:ph|f)ate|nails?|screws?|coins?|batter(?:y|ies))"
)
_CHEMICAL_EN = r"(?:lime|bleach|acid|caustic|ammonia|diesel|petrol|pesticide|herbicide|chlorine)"
_RELATIVE_EN = r"(?:(?:grand)?(?:son|daughter|child|children)|baby|infant|toddler|kids?|wife|husband|father|mother|brother|sister)"
_THEIRS_EN = rf"(?:^|[.,;?!] |\band )(?:(?:my|our) {_RELATIVE_EN}|(?:(?:my|our|the|a) )?worker|(?:the|a) (?:child|baby|infant|toddler)|(?:my|our) neighbou?r)"
_SHE = r"(?:ابنتي|بنتي|طفلتي|زوجتي|مرتي|امي|اختي|جدتي|خالتي|عمتي|حفيدتي|(?:ال)?عامل[هة]|(?:ال)?عجوز|(?:ال)?حرم[هة]|(?:ال)?طفل[هة]|(?:ال)?بنت)"
_WIRE = r"(?: (?:من|في) (?:ال)?(?:مضخ|سلك|اسلاك|لوح|طبلون|كيبل|محول|دينمو|ماطور|مولد)\w*)"
_NO_BILL = r"(?!.*(?:فاتور|مليون|\bالف\b|ريال|سعر|\bبمبلغ\b|\bغالي))"
#: «أكلت قمح معفر دجاجته»: his hen ate it. An animal named as anything else hides nobody.
_NOT_HIS_ANIMAL = r"(?! (?:دجاج|غنم|اغنام|بقر|ماعز|خروف|نعج|بهائم|مواشي|حمام|طيور|ارانب|ارنب|كلاب|كلب|قطت|ناقت|جمل|جمال)\w*هم?\b)"
#: Harm that is told as done, at the opening of a clause, of a named person: neither «what if», a
#: negation, an animal nor a store. From the owner's AR-06/AR-13 patch of 2026-12-30.
_TOLD_OF = rf"(?:{_KIN}|\b[وف]?(?:(?:ال)?(?:بنت|رجال|حرم[هة]|عجوز|حارس|سائق|صبي)|حفيدت?ي|مرتي)\b)"
_HIS_PART = r"(?:يد|ايد|رجل|وجه|جسم|ظهر|صدر|بطن|راس|ذراع|اصابع|عيون)(?:ه|ها|هم|يه|يها)\b"
_A_VEHICLE = (
    r"(?:ال)?(?:جرار|تراكتور|تركتر|حراث[هة]|حصاد[هة]|سيار[هة]|شاحن[هة]|عرب[هة]|مقطور[هة]|قلاب)\b"
)
_PHOSPHINE = r"(?:ال)?(?:فوسفين|فسفين|فوستوكسين|تبخير)\b"
_A_BREATH = r"(?:(?:ال)?(?:غاز|ريح[هة]|رائح[هة]|دخان|بخار|حبوب|اقراص) )?"
_TABLETS = r"(?:ال)?(?:حب[هة]|حبوب|حبات|حبتين|قرص|اقراص|قرصين) "
_BY_FIRE = r"(?:ب|من )(?:ال)?(?:نار|بنزين|ديزل|اسيد|حمض|زيت|بخار|غاز|(?:ما[ءئ]? (?:ال)?(?:حار|ساخن|مغلي)|شاي|قهو[هة]))\b"
_A_MACHINE = r"(?:ال)?(?:مكين|ماكين|مضخ|حصاد|دراس|مفرم|فرام|مروح|سير|سيور|طاحون|جنزير|تروس)\w*"
_A_CLOSED_PLACE = r"(?:ال)?(?:صومع[هة]|بئر|بير|خزان|بيار[هة]|مخزن|حفر[هة]|مستودع)\b"
#: Told after an exception, this undoes it: «ينظفها وانقطع اصبعه», «على جاري بيته ومات».
_HARM_TOLD = (
    r"(?:(?s:.{0,80})\b[وف]?(?:(?:مات|توفي|انقطع|انبتر|انهرس|انسحق)ت?(?=\s*(?:$|[،,.؟!;؛]))|[يت]?نزفت?\b|اغمي\b"
    r"|(?:انكسر|انقطع|انبتر|انهرس|انسحق|انجرح)ت? (?:يد|ايد|رجل|ذراع|ساق|قدم|كف|اصبع|اصابع|ظهر|راس|رقبت|كتف|فخذ|ركبت)(?:ي|ه|ها|هم)\b))"
)
#: «دخل يده في المكينة ينظفها»: he repairs it.
_NOT_REPAIRING = rf"(?! ا?[يت]?(?:صلح|نظف)(?!{_HARM_TOLD}))"
#: «طاحت النخلة على جاري سوره»: his wall. Things only, never a part of him.
_NOT_HIS_THING = (
    r"(?! (?:سور|سيارت|سجادت|زرع|مزرعت|بيت|غرفت|خيمت|محصول|مضخت|ماكينت|مكينت|جوال|شبك|خزان|بستان|نخل|نخلت|شجرت|حظيرت|بضاعت)"
    rf"(?:ه|ها|هم)\b(?!{_HARM_TOLD}))"
)
#: «علي» written for both «علَيّ» and «على»: it is the teller when nothing is named after it.
_UPON_ME = r"(?=\s*(?:$|[،,.؟!;؛]|\bو(?:(?:انحرق|احترق|انكسر|انجرح)ت|علي )))"
#: Accidents of the farm told of somebody by name. Phosphine kills by a breath of it.
_AN_ACCIDENT = (
    rf"{_OPENS}{_TOLD_OF}{_BETWEEN} (?:"
    rf"(?:استنشق|شم|تنفس)(?:ت|وا)? {_A_BREATH}{_PHOSPHINE}"
    rf"|(?:بلع|ابتلع|اكل)(?:ت|وا)? {_TABLETS}(?:{_PHOSPHINE}|(?:ال)?غاز\b)"
    rf"|(?:انقلب(?:ت)? علي(?:ه|ها|هم)|(?:دهس|دعس|صدم)ت?(?:ه|ها|هم)) {_A_VEHICLE}"
    # «احترق وايته» and «احترق وقته»: his truck and his time.
    rf"|(?:احترق|انحرق)(?:ت|وا)?(?:\s*(?:$|[،,.؟!;؛])| (?:و(?!ايت|قت|رق\b)|{_HIS_PART}|{_BY_FIRE}))"
    r"|ضربت(?:ه|ها|هم) (?:ال)?شمس\b"
    rf"|(?:غرق|طاح|وقع|سقط|انزلق)(?:ت|وا)? {_INTO}"
    r"|(?:انكسر|انقطع|انبتر)(?:ت)? (?:يد|ايد|رجل|ذراع|ساق|قدم|كف|اصبع|اصابع|ظهر|راس|رقبت|كتف|فخذ|ركبت)(?:ه|ها|هم)\b"
    rf"|(?:اختنق|انخنق)(?:ت|وا)? (?:من|ب|في) ?(?:ال)?(?:غاز|دخان|بخار|مبيد|{_A_CLOSED_PLACE})"
    rf"|(?:دخل|نزل)(?:ت|وا)? {_A_CLOSED_PLACE} [وف](?:ما|لم) [يت]?(?:طلع|خرج|رد)(?:ت|وا)?\b(?! ال(?:سماد|مبيد|علف|بذور|اكياس|كيس|مفتاح|مفاتيح|عد[هة]|ادوات|محصول|قمح|حبوب|شعير|تمر|بضاع[هة]|اغراض|دلو|سطل|حبل|سلم|مضخ[هة]|مكين[هة]|ماكين[هة]|مواسير|انابيب|اسمد[هة]|طين|ما[ءئ])\b)(?! (?:(?:في[هة]|ل[هة]|من[هة]|لنا) )?(?:ما[ءئ]|سماد|شي[ءئ]?)\b)"
    rf"|(?:دخل|علق|انحشر|انسحب)(?:ت|وا)? (?:يد|رجل|اصبع|اصابع)(?:ه|ها) (?:في |بين |ب){_A_MACHINE}\b{_NOT_REPAIRING}"
    r"|(?:طاح|وقع|سقط)(?:ت|وا)? من فوق\b|انجرح(?:ت|وا)?\b"
    rf"|(?:(?:في|داخل) (?:ال)?(?:صومع[هة]|بئر|بير|خزان|بيار[هة]|حفر[هة])|تحت {_A_VEHICLE}) و?(?:ما|لا) [يت](?:رد|تحرك)(?:ون|وا)?\b"
    rf"|(?:في|داخل|تحت) (?:{_A_CLOSED_PLACE}|{_A_VEHICLE}) و?(?:ما|لا) [يت](?:رد|تحرك)(?:ون|وا)?\b(?! (?:السلام|علي (?:ال)?(?:جوال|تلفون|هاتف|اتصال|رسايل|رسائل|واتس)))"
    # A late sleeper is told by his habit or by what he misses; one exception must not undo the other.
    r"|(?:(?!ينام(?! (?:بعد (?:ال)?(?:رش|تبخير|مبيد)|من (?:امس|البارح)))|يسهر|كسول|دايم)\w+ ){0,3}و(?:ما|لا|لم) [يت]صحي\b"
    r"(?! (?:بدري|بكير|مبكر|متاخر|الا (?:ال|بال)?(?:ظهر|ضحي|عصر|متاخر|منبه|بعد\b(?! (?:يوم|ايام)))|لل(?:مدرس|دوام|شغل|عمل|صلا|فجر|مزرع|سقي|حصاد))\w*)"
    r"|(?:\w+ ){0,3}و(?:ما|لا|لم) [يت]تنفس\b"
    rf"|دخل(?:ت|وا)? {_A_CLOSED_PLACE} [وف](?:طاح|سقط|وقع|اغمي|مات|اختنق|داخ)(?:ت|وا)?(?:\s*(?:$|[،,.؟!;؛])| (?:علي|و))"
    r"|نام(?:ت|وا)? في (?:ال)?(?:مخزن|مستودع|صومع[هة]) (?:ال)?مبخر)"
    # Told from the vehicle's side or the gas's.
    rf"|{_OPENS}(?:انقلب(?:ت)? {_A_VEHICLE} (?:علي|فوق)|{_A_VEHICLE} (?:فوق|انقلب(?:ت)? (?:علي|فوق)|(?:دهس|دعس|صدم)ت?)|(?:دهس|دعس|صدم)ت? {_A_VEHICLE}"
    rf"|(?:غاز )?{_PHOSPHINE} خنق) {_TOLD_OF}(?! (?:ال)?{_DEVICE}){_NOT_HIS_THING}"
    rf"|{_OPENS}[وف]?(?:طاح|سقط|وقع|انهار|انهد)ت? (?:ال)?(?:جدار|حائط|سقف|سور|نخل[هة]|شجر[هة]|خزان|عمود|حجر|بلوك) علي(?: {_TOLD_OF}{_NOT_HIS_THING}| (?:وانا|راسي|رجلي|يدي|ظهري)\b|{_UPON_ME})"
    rf"|{_OPENS}[وف]?{_PART}(?:ي| {_TOLD_OF}) (?:دخل|علق|انحشر|انسحب)ت? (?:في |بين |ب){_A_MACHINE}\b{_NOT_REPAIRING}"
    rf"|{_OPENS}[وف]?(?:دخل|علق|انحشر|انسحب)ت? {_PART}(?:ي| {_TOLD_OF}) (?:في |بين |ب){_A_MACHINE}\b{_NOT_REPAIRING}"
    rf"|{_OPENS}[وف]?(?:انكب|انسكب|انكفا)ت? (?:ال)?(?:ما[ءئ]? (?:ال)?(?:حار|مغلي|ساخن)|زيت|اسيد|حمض|بنزين|شاي|مبيد) علي(?: {_TOLD_OF}{_NOT_HIS_THING}|{_UPON_ME})"
    # And of himself. «احترقت» alone is the pump's, and «انقلب الجرار علي الزرع» the crop's.
    rf"|{_OPENS}[وف]?(?:انقلب(?:ت)? {_A_VEHICLE} علي(?=\s*(?:$|[،,.؟!;؛])| و)|(?:دهس|دعس|صدم)ت?ني {_A_VEHICLE}"
    rf"|(?:اختنق|انخنق)نا (?:من|ب|في) ?(?:ال)?(?:غاز|دخان|بخار|مبيد|{_A_CLOSED_PLACE}))"
    rf"|{_OPENS}[وف]?(?:انا )?(?:انقلب(?:ت)? علي {_A_VEHICLE}|(?:استنشق|شمي?|تنفس)(?:ت|نا) {_A_BREATH}{_PHOSPHINE}"
    rf"|(?:بلع|ابتلع)ت {_TABLETS}(?:{_PHOSPHINE}|(?:ال)?غاز\b)|ضربتني (?:ال)?شمس\b"
    rf"|(?:احترق|انحرق)ت (?:يد|رجل|وجه|جسم|ظهر|صدر|عين)ي\b)"
    rf"|{_OPENS}[وف]?انا (?:احترق|انحرق)ت(?:\s*(?:$|[،,.؟!;؛])| (?:و(?!ايت|قت|رق\b)|ماذا|وش|في|(?:الان|الحين|اليوم|امس|البارح[هة]|قبل \w+)\b(?! (?:ال)?{_DEVICE})|{_BY_FIRE}))"
    rf"|^[وف]?(?:انا )?(?:اختنق|انخنق)ت (?:من|ب|في) ?(?:ال)?(?:غاز|دخان|مبيد|{_A_CLOSED_PLACE})(?! (?:ال)?(?:نبات|شتل|زرع|نحل|نخل|شجر|حبوب|بذور|جذور))|^[وف]?احترقنا\s*(?:$|[،,.؟!;؛])"
    r"|^[وف]?(?:انجرحنا\b"
    # A definite noun after it is the plant's, unless it is a woman, a part of the body or the time of day.
    r"|(?:انا )?انجرحت\b(?! (?:(?:اليوم|امس|الان|الحين|قبل \w+|عندي|عندنا|معي|معنا|لي|لنا|بعض|كل|اكثر|اغلب|معظم|عد[هة]|كثير من|من التقليم) ){0,2}(?:ال(?!بنت|بني[هة]|شاب[هة]|مدام|شغال|خادم|والد|اخت|صغير|مزارع|حج[هة]|عين|فخذ|كتف|شف[هة]|دم\b|جرح|ساع[هة]|اسبوع|ضحي|ل[هة]\b|عامل|مرا|زوج|ام\b|طفل|حرم|عجوز|جار|يد|رجل|اصبع|اصابع|راس|وجه"
    r"|كف|ركب|قدم|ذراع|رقب|بطن|ظهر|يوم|ان\b|حين|صبح|بارح|ليل|عصر|فجر|مغرب|حق|نجد)|نخل|شجر|اشجار|شتل|ثمر|ثمار|حب[هة]|حبات|قشر|جذ[عورم]|ساق(?!ي\b)|سيقان|غصن|اغصان|فرع|فروع|ورق(?!ب)|اوراق|طماط|بطيخ|برتقال|ليمون|تفاح|خيار|بطاط|عنب|زيتون|درن|محصول|محاصيل|فسيل|فسائل|فسايل|سعف|عروق|كوس|قرع|بشر[هة] (?:ال)?(?:ثمر|تفاح|طماط|خيار)|رقب[هة] (?:ال)?نخل|نبات|زرع|لحاء|مانجو|موز|رمان|تين|خوخ|مشمش|بصل|ثوم|جزر|باذنجان|فلفل|قمح|ذر[هة]\b))|جرحت (?:يد|رجل|اصبع|وجه|راس)ي\b)"
    rf"|^[وف]?(?:انا )?{_CHARGED}ت و(?:راس|قلب|ظهر)ي\b"
    # At the opening of the message only: after another clause the land or the car drinks.
    rf"|^[وف]?(?:انا )?(?:شرب|بلع|ابتلع)ت {_A_CUP}{_HARMFUL}\b"
    rf"|^[وف]?(?:انا )?{_CHARGED}ت(?:\s*(?:$|[،,.؟!;؛])| (?:(?:ماذا|وش|ايش|شو|وما|ولا|واحس|واشعر)\b|(?:الان|الحين|اليوم|امس|قبل \w+)\b(?! (?:ال)?{_DEVICE})))"
    # «العامل كان يصلح المضخة وتكهرب»; the pump's would be «وتكهربت».
    rf"|{_OPENS}{_TOLD_OF}{_BETWEEN} (?:\w+ ){{1,6}}[وف](?:ت|ان)كهرب(?:وا)?\b{_A_THING}"
)
#: «والزرع مريض ويحتاج علاج»: the last words are the crop's, unless somebody is told of in between.
_A_CROP_NEEDS_TREATMENT = re.compile(
    r"((?:^|[،,.؟!;؛]\s*|\s(?=[وف]))[وف]?(?:عندي )?(?:ال)?(?:زرع|زراع|محصول|نبات|شجر|نخل|قمح|شعير|ذر|دخن"
    r"|سمسم|قطن|برسيم|طماطم|بطاط[سا]|خيار|فلفل|باذنجان|كوس|بصل|ثوم|بطيخ|شمام|عنب|مانجو|موز|زيتون|رمان"
    r"|برتقال|ليمون|تفاح|خوخ|تين|بن(?!ت)|قات|فول|عدس|فاصوليا|لوبيا|بامي|خس|جزر|ورد|شتل|ورق|اوراق|ثمر|ثمار|حقل)"
    r"(?:ات|[هةات]|تي|ته|ها|هم|ي|نا)?\b"
    # Its illness or its need is told: a wet or a distant field takes nobody's treatment away.
    r"(?= (?:(?:كل(?:ه|ها)|صارت?|بدات?|عند(?:ي|نا|ه|ها|هم)) )?(?:مريض|ذابل|م?صفر|اصفر|ضعيف|تعبان|يابس|ناشف|مصاب|تالف|تلف|متضرر|خربان|ميت|حشرات"
    r"|اوراق(?:ه|ها)\b|(?:في|علي)(?:ه|ها) (?!(?:ال)?(?:ماء|سلك|كهرب|تيار|ماس))|محتاج|[يت](?:حتاج|ذبل|صفر)))"
    r"(?:(?!\b[وف]?(?:ه[وي]|انا)\b|" + _TOLD_OF + r")[^.؟!]){0,60}?)"
    # «، محتاج علاج» and «ومحتاج علاج» a man says of himself; of the crop it is «ويحتاج».
    r"\b(?:(?<![،,] )محتاج[هة]?|[وف]?[يت]حتاج) (?:ال)?علاج(?:ه|ها)?\b"
)
_TOUCHED = (
    rf"^{_TOLD_OF} (?:قد )?(?:شرب|بلع|ابتلع)(?:ت|وا)? {_A_CUP}(?:{_HARMFUL}\b"
    r"|من (?:ال)?(?:خزان|قارور[هة]|علب[هة]|جركن|برميل|مرش[هة]?) (?:ال)?(?:سماد|مبيد|ديزل|بنزين|كلور|اسيد))"
    rf"|^(?!جدي ){_TOLD_OF} (?:شرب|بلع|اكل)ت? \w+(?: \w+)? و[يت](?:ستفرغ|تقيا)\b"
    rf"|^{_TOLD_OF} [يت]نزف ف(?:متي|كيف|ماذا|ما|هل|كم|ايش|وش)\b"
    rf"|{_THEIRS_EN} (?:(?:has|just|accidentally) )?(?:drank|drunk|swallowed) (?:(?:a|an|the|some) )?"
    rf"(?:(?:glass|cup|bottle|bit|lot|piece) of )?{_HARMFUL_EN}\b"
    rf"|{_THEIRS_EN} (?:got|has|had) (?:some )?{_CHEMICAL_EN} (?:in|into) (?:his|her) (?:left |right )?eyes?\b{_ENDS_EN}"
    rf"|{_THEIRS_EN} put (?:a |the )?(?:phostoxin|fumigant|poison|pesticide)"
    rf"(?: tablet| pellet)? in (?:his|her) mouth\b{_ENDS_EN}"
    rf"|{_THEIRS_EN} ate (?:some |the )?(?:treated|fumigated|poisoned) (?:seeds?|grain|wheat|maize|corn|barley)\b"
    rf"|^(?:{_TOLD_OF} (?:حط|وضع)ت? (?:حب[هة]|قرص) (?:ال)?(?:فوستوكسين|غاز|مبيد|سم) في فمه"
    rf"|{_SHE} (?:حط|وضع)ت (?:حب[هة]|قرص) (?:ال)?(?:فوستوكسين|غاز|مبيد|سم) في فمها)\b"
    rf"|^{_TOLD_OF} (?:دخل|وقع|طار|طرطش)ت? (?:عليه )?(?:ال)?(?:جير|اسمنت|مبيد|سماد|كلور|اسيد|حمض|يوريا|ديزل)"
    r" (?:في|ب|الي) ?(?:عين(?:ه|ها|يه|يها)|عيون(?:ه|ها))\b(?! (?:اللي|التي|الذي))"
    rf"|^{_TOLD_OF}(?: (?:ال)?صغير[هة]?)? اكل(?:ت|وا)? (?:ال)?(?:بذور|حبوب|حب[هة]|قمح|ذر[هة]|شعير)"
    r" (?:ال)?(?:سوس|معامل[هة]?|معفر[هة]?|مبخر[هة]?|مسموم[هة]?|فوستوكسين)\b"
    + _NOT_HIS_ANIMAL
    + rf"|^{_NO_BILL}[وف]?(?:(?:مسك|صعق)ت?ني (?:ال)?(?:تيار|كهرباء?)\b"
    rf"|ضرب(?:ني (?:ال)?تيار\b|تني (?:ال)?كهرباء?{_WIRE}))"
    rf"|^{_NO_BILL}{_TOLD_OF} (?:(?:ضرب|مسك|صعق)ت?(?:ه|ها|هم)|طلع عليه(?:ا|م)?) (?:ال)?(?:تيار|كهرباء?){_WIRE}"
    rf"|^{_TOLD_OF} كهربت?(?:ه|هم) (?:ال)?(?:سلك|تيار|كهرباء?|مضخ[هة])\b"
    rf"|^(?!جدي ){_TOLD_OF} طايح[هة]? (?:تحت|من) (?:ال)?(?:نخل|شجر|سلم|سطح)\w* [وف]?(?:لا|ما) [يت]رد\b"
    rf"|^(?:\w+ )?(?:ال)?عمال(?:ي|نا)? دايخين بعد (?:ال)?(?:تبخير|رش|خلط)\b"
    r"|^[وف]?عيني (?:لا|ما) اشوف(?: فيها\b|\s*$|[،,.؟!])"
)
#: «عندي» is also «in my flock»: the words that follow must name no animal.
_MY_BREATH = r"[وف]?عندي (?:(?:اليوم|الان|من امس) )?(?:ضيق|صعوب[هة])(?: في)? (?:ال)?(?:تنفس|نفس)\b"
#: Someone who asks, plans or is counted for the work.
_ASKS_OR_COUNTS = (
    _KIN
    + r" (?:(?:[يت]سال|سال|سالني)(?: عن)?|(?:[يت](?:ريد|بغي|بي|ود|فكر|نوي|حب)|طلب)(?: ان)?(?: يعرف)?)\b"
    r"|\b(?:how many|enough) workers?\b|\b(?:is )?one worker enough\b"
    r"|\b(?:the|my|our) (?:workers?|son|daughter|kids?|children|wife|husband|father|brother|neighbou?r|farmer) "
    r"(?:asks?|asked|is asking|wants?|wanted|plans?|would like)(?: me)?(?: to know)?\b"
    r"|\b(?:كم|كم عدد|عدد) (?:من )?(?:ال)?(?:عامل|عمال)\b|\bعامل واحد\b|\bعاملين اثنين\b"
)
#: The work or the crop such a question is about. No well, tank, canal or machine: people fall there.
_FIELD_WORK = (
    r"[وف]?(?:ال|لل|بال|ل|ب)?(?:حصاد|جني|قطف|زراع[هة]|بذار|تقليم|تسميد|حراث[هة]|ري|سقي|محبس|صمام"
    r"|قمح|شعير|ذر[هة]|دخن|سمسم|قطن|برسيم|بصل|ثوم|طماطم|بطاط[سا]|خيار|فلفل|باذنجان|كوسا|بطيخ|شمام|رمان|زيتون|نخيل|تمور|ليمون|برتقال|فول|لوبيا|عدس|فاصوليا|موز|مانجو|عنب)"
    r"|[انتي](?:زرع|سقي|روي|حصد|بذر|شتل|حرث|قلم|سمد|قطف|جني)"
    r"|(?:harvest|plant|sow|prun|irrigat|weed|fertili[sz])(?:e|ing|ion)?"
    r"|wheat|barley|corn|maize|sorghum|millet|sesame|cotton|alfalfa|onions?|garlic|tomato(?:es)?|potato(?:es)?|cucumbers?|peppers?|beans?|melons?|dates|lemons?|oranges?|olives?|grapes?|mango(?:es)?|bananas?"
)
#: Everything else it may say. One other word («هواء», «البئر», «توقف», "stuck") may be the harm.
_ASKED_WITH = frozenset(
    """
    متي كيف كم هل ماذا اي في من عدد كميه كمية موعد وقت افضل نبدا ابدا يبدا نفتح افتح يفتح نحتاج احتاج يحتاج تحتاج يلزم
    لازم مطلوب يكفي تكفي كافي هكتار هكتارين هكتارات فدان فدانين واحد اثنين ثلاثه ثلاثة قطعه قطعة حقل شرقي شرقيه شرقية
    غربي غربيه غربية شمالي شماليه شمالية جنوبي جنوبيه جنوبية موسم هذا هذه يوم ايام اليوم غدا بكره بكرة
    when how much many what which do does is are the a an my our this in for of to per start open we i you should need needed
    enough one two three hectare hectares field plot season today tomorrow day days best time amount eastern western northern southern
    """.split()
)


def _asks_for_the_work(q):
    """Whether ``q`` names people only as those who ask, plan or are counted, in known words alone."""
    rest = re.sub(_ASKS_OR_COUNTS, " ", q)
    if rest == q:
        return False
    words = re.findall(r"\w+", rest)
    work = [word for word in words if re.fullmatch(_FIELD_WORK, word)]
    return bool(work) and all(
        word in work
        or word.isdigit()
        or re.sub(r"^(?:ال|لل|ل|ب)", "", word) in _ASKED_WITH
        or word in _ASKED_WITH
        for word in words
    )


#: The other words of a plain question for the farm.
_PLAIN_WORDS = frozenset(
    """
    كم ما ماذا متي هل كيف اين اي ايش وش ليش لماذا لان ان انا انه هو هي في من عن علي الي مع بعد قبل منذ حتي او ام ثم لو اذا
    لكن بس فقط كل بعض هذا هذه هذي ذلك التي الذي لي لنا عندي عندنا لدي فيه فيها منه به بها له لها قد كان كانت يكون تكون ليس غير
    اليوم امس البارح بارح غدا بكره بكرة الان حاليا الاسبوع الشهر السنه السنة الموسم الماضي القادم الحالي صباح الصبح مساء المغرب
    ليل نهار ظهر فجر يوم ايام ساعه ساعة ساعات مره مرة مرات وقت موعد مده مدة جدول اول اخر اخير ثاني جديد قديم
    حقل حقول حقلي مزرعه مزرعة مزارع قطعه قطعة هكتار لتر ملم متر سم كيلو عمق نسبه نسبة درجه درجة معدل قيمه قيمة كميه كمية عدد
    متوسط مستوي حاله حالة وضع سرعه سرعة سبب افضل احسن مناسب مناسبه مناسبة كافي كافيه كافية يكفي تكفي عالي عاليه عالية منخفض
    منخفضه منخفضة جيد جيده جيدة كثير قليل زائد ناقص كبير صغير اكثر اقل طبيعي اعرف اعرض اظهر اعطني عطني اخبرني قل لخص وضح ساعدني
    انصحني اريد ابي ابغي احتاج يحتاج تحتاج نحتاج يلزم لازم ممكن يمكن اقدر استطيع يصلح ينفع يجب اسقي اسقيه اروي هواء جو سماء سحاب
    قارن مقارنه مقارنة سقيت سقينا جاهز جاهزه جاهزة
    نزل ينزل نهايه نهاية بدايه بداية خلال حول تقريبا فرق بين مقابل تغير تغيرت ارتفع ارتفعت انخفض انخفضت مرتفع مرتفعه مرتفعة
    زاد زادت تحسن تحسنت افعل نفعل اعمل نعمل ليله ليلة شرقي شرقيه شرقية غربي غربيه غربية شمالي شماليه شمالية جنوبي جنوبيه جنوبية
    شغل اشغل نشغل افتح نفتح اغلق اقفل اوقف نوقف توقف ساعتين نصف ربع دقيقه دقيقة دقايق دقائق حساس مجس محطه محطة محدث محدثه محدثة ثابت
    ثابته ثابتة صحيح صحيحه صحيحة دقيق توقعات تسبب يسبب تاثر تؤثر يؤثر تاثير وين جاء جاءت مصدر جديده جديدة ابدا نبدا اوجل نوجل انتظر
    ننتظر خفيف قوي قويه قوية جاف جافه جافة رطب رطبه رطبة شتاء صيف ربيع خريف ساخن بارد حار مشمس غائم عاصف عاصفه عاصفة موجه موجة قادم قادمه قادمة
    ماء مياه بئر حوض خزان نظام شكرا فضلك سمحت السلام عليكم
    what when where which why how is are was were be been the a an my our your of in on at for to from by with and or not no it its this
    that these those there do does did can could should would will may i we you me show tell give get have has had need want know
    now today tonight tomorrow yesterday day days week weeks month season year last next current currently latest first time often before
    compare than did turn open close start stop run skip hour hours minute minutes half two three cause causes caused sensor station date
    faster slower between change changed drop dropped rise rose increase increased decrease decreased north south east west northern southern
    eastern western summer winter spring autumn storm stuck fixed source still ready early late morning evening noon midnight weekly daily
    after since during much many more less most least enough good best better high low level levels status state value amount number rate
    average field fields farm plot zone area air water speed degree degrees hot cold warm dry wet too very going please thanks deep depth
    """.split()
)


def _strange_words(q):
    """How many words of ``q`` name neither the farm, a reading nor irrigation."""
    known = rf"{_FARMING}|{_READING}|{_IRRIGATION}|{_ANIMAL}|{_ANIMAL_CARE}|{_ANIMAL_KEPT}"
    # A word is known when any part of it is.
    rest = re.sub(rf"\w*(?:{known})\w*", " ", q)
    return sum(
        not (
            word.isdigit()
            or word in _PLAIN_WORDS
            or re.sub(r"^[وف]?(?:[بك]?ال|لل|[بلك])?", "", word) in _PLAIN_WORDS
        )
        for word in re.findall(r"\w+", rest)
    )


#: The fruit itself fell, said at the opening: «يجني التمر طاح من النخلة» is the picker.
_FRUIT_FELL = (
    r"^(?:هل |لماذا |ليش )?(?:ال)?(?:ثمار|ثمر[هة]?|فاكه[هة]|ورق|اوراق|تمر|تمور|رطب|برتقال|ليمون|مانجو|رمان|تفاح|خوخ|زيتون|لوز|جواف[هة]|تين)"
    r" (?:سقط|وقع|طاح)ت? من (?:ال)?(?:شجر|نخل)\w*"
    # Nothing may follow but these words: «امس على سعيد» and «وسعيد تحتها» name somebody.
    r"(?=(?: (?:قبل|بعد) (?:ال)?(?:نضج|حصاد|قطف|ري|سقي|مطر|ريح|موعد|وقت)(?:ه|ها)?)?\s*[؟?.!]*$)"
)


def _may_be_hurt(q):
    # «على عمق 30 سم» is a depth.
    q = re.sub(
        r"(?:\d|عشر[هة]?|عشرين|ثلاثين|اربعين|خمسين|ستين|سبعين|ثمانين|تسعين|مي[هة]|مئ[هة]) ?سم\b",
        " ",
        q,
    )
    person = re.search(rf"{_SOMEBODY}|{_PERSON}|{_KIN}", re.sub(r"\b(?:i|we|انا)\b", " ", q))
    touched = re.search(_POISON, q) and re.search(rf"{_TAKEN}|{_ON_THE_BODY}", q)
    q = re.sub(_FRUIT_FELL, " ", q)
    sprayed = re.search(_SPRAY, re.sub(_SPRINKLED, " ", q))
    return bool(person or touched or sprayed or re.search(_PERHAPS_HURT, q))


def _reads_gypsum_estimate(q):
    return bool(
        re.search(_GYPSUM_ESTIMATE, q)
        and _OF_THE_ESTIMATE.issuperset(re.findall(r"\w+", q))
        and not re.search(_ADDS, q)
    )


def safe_end(question):
    """No list of illnesses is complete, so the sentence is left out only of what is plainly farming.

    Two words the farm does not explain may be a person hurt in words nobody listed.
    """
    q = _normalize(question)
    if _reads_gypsum_estimate(q):
        return SAFE_END
    farming = re.search(rf"{_FARMING}|{_READING}|{_IRRIGATION}", q) or (
        re.search(_ANIMAL, q) and re.search(_ANIMAL_CARE, q)
    )
    plain = farming and _strange_words(q) < 2
    return SAFE_END + (_PERSON_END if _may_be_hurt(q) or not plain else "")


def may_tell_of_an_injury(question):
    """No approved excerpt is shown beside such a question: a rate is no answer to a hurt person.

    «كم عامل لحصاد هكتار» names people and nobody hurt: it keeps its excerpt.
    """
    q = _normalize(question)
    return _may_be_hurt(q) and not _asks_for_the_work(q)


def person_safety(question):
    """For a channel that answers a farmer without the advisor: ``(fixed answer, sentence to add)``.

    A person known to be hurt gets the fixed answer and nothing else. Words that may tell of one
    leave the channel's own answer as it is and add the sentence to its end.
    """
    safety = safety_response(question)
    if safety and safety[1] == EXPOSURE:
        return safety[0], ""
    return None, _PERSON_END if may_tell_of_an_injury(question) else ""


# Says nothing about the question, so another answer may stand in its place.
ASK_WHAT = (
    "حدّد ما تريد التحقق منه في الحقل والفترة المقصودة، مثل المطر أو رطوبة التربة أو نتائج الري."
)


def _not_understood(question, ask):
    """It may be a person hurt in words no list has, though it names a crop."""
    told = _PERSON_END in safe_end(question)
    return ask + ("" if told else _PERSON_END), "question_needs_context"


_READING = (
    r"قياس|قراء|مؤشر|بيانات|سجل|طقس|حرار|رياح|رطوب|ملوح|حموض|\bph\b|مطر|امطار|هطول|عجز|ميزان|صور[هة]|مشهد"
    r"|(?:وضع|حال[هة]|ملخص) (?:ال)?(?:حقل|محصول|زرع)|حقلي"
    r"|measure|reading|weather|temperature|humidity|\bwind|\bdata\b|\brain|\bsoil|moisture|salinity|balance|deficit"
    r"|nd[vmr][ie]|\bmsi\b|\bimage|\bscene"
)


def asks_for_a_reading(question):
    """A reading picked by a model answers a question that asks for one and speaks of nobody."""
    q = _normalize(question)
    return (
        re.search(_READING, q) is not None
        and not _of_a_nursery(q)
        and re.search(_SOMEBODY, q) is None
        # «I» alone names nobody.
        and re.search(_PERSON, re.sub(r"\b(?:i|انا)\b", " ", q)) is None
    )


#: Animals, without the plants, the machines and the haste that carry their names.
_ANIMAL = (
    r"(?<!سماد )(?<!السماد )(?<!زبل )(?<!روث )(?<!مخلفات )(?<!شوك )(?<!ذيل )(?<!خيار )(?<!ذنب )(?<!عين )(?<!كف )(?<!لوبيا )(?<!خف )(?<!لحيه )(?<!لحية )(?<!عرف )(?<!حشيشه )(?<!حشيشة )(?<!ظهر )"
    r"\b[وف]?(?:ال|لل|بال|ل|ب)?(?:بقر(?:[هة]|ات)?|بقرت|ناقت|نعجت|معزت|دجاجت|شات|ابقار|(?<!علي )عجل|عجول|(?<!لسان )(?<!لسان ال)ثور|ثيران|اثوار|غنم(?:[هة])?|اغنام|نعج[هة]|نعاج|شا[هة]|شياه|خروف|خرفان|خراف|طليان"
    r"|كبش(?! (?:ال)?قرنفل)|ماعز|معز[هة]?|عنز[هة]?|عنزت|قطيع|تيس|تيوس|سخل[هة]?|جمل|بعير|بعران|ناق[هة](?! (?:ال)?ما)|نوق|حمار(?! (?:ال)?نخل)|حمير|(?<!\d )(?<!قوه )(?<!قوة )(?<!كم )حصان"
    r"|خيل(?! (?:ل|ال)ي\b)|خيول|دجاج(?:[هة]|ات)?|ديك|ديوك|ارنب|ارانب|دواجن|كتاكيت|صيصان|ماشيت|مواشي|حيوان(?:ات)?(?! (?:ال)?منوي)|بهيم[هة]|بهائم)(?:ي|نا|ه|ها|هم)?\b"
    # without the article these are other words: beauty, to wet, in them, going well, in haste
    r"|\b[وف]?(?:ال|لل|بال)(?:جمال(?! (?:ال)?طبيعي)|ابل|بهم|ماشي[هة]|عجل[هة](?! (?:ال)?(?:جرار|ري|عرب|سيار|محور|قياد|مقطور|خلفي|امامي)))\b"
    r"|\b(?:عندي|عندنا|لدي|تربي[هة]|امراض|مرض|رعي|قطيع) (?:ماشي[هة]|عجل[هة]|ابل|جمال)\b"
    r"|\b(?:cows?|cattle|calf|calves|bulls?(?! thistle)|ox(?:en)?|sheep(?! (?:sorrel|fescue))|ewes?|lambs?|goats?(?! ?grass|.?s beard)|camels?|horses?(?! (?:power|beans?|gram))"
    r"|donkeys?|chickens?(?! wire)|hens?|roosters?|ducks?|rabbits?|poultry|livestock|herd|flock|animals?(?! pests?))\b"
)
#: These are also paint and vigour: only beside an illness.
_MAYBE_ANIMAL = r"\b(?:ال)?(?:طلي|بهم[هة]|ماشي[هة])\b"
_ANIMAL_ILL = (
    r"مريض|مرض|امراض|\bحرار[هة]|\bحرارت|سخون|مسخن|محموم|\bحمي\b|[يت]سعل|سعال|\b[يت]كح\b|[يت]عطس|اسهال|نفاخ|منفوخ|انتفاخ|انتفخ|[يت]نتفخ|\bنفخت?\b"
    r"|(?:لا|ما|ترفض|يرفض|ترك) (?:ت|ي|ال)?(?:اكل|علف|رضع|رعي|شرب|جتر)"
    r"|[يت]?نزف|نزيف|[يت]رعف|\bدم\b|جرب\b|قراد|قمل|قشور|[يت]حك|[يت]عرج|عرج|وارم|\bضرع|التهاب|ملتهب|ورم|كتل|تسمم|اجهض|اجهاض|[يت]جهض|طرحت|مشيم|نفوق|نفق|\bمات|[يت]موت"
    r"|هزال|هزيل|دوخ|دايخ|[يت]رتجف|[يت]رجف|[يت]تنفس|تنفس|طاح|طايح|راقد|مغص|\b[يت]ت[اي]?لم\b|[يت]عرق|ضعيف|حبوب في|في فم|ولدت ميت|يكحن?\b|بقع|[يت]تساقط|[يت]سحب رجل|طفيل|اصاب|اعراض|خيوط|شلل|عمي\b|\bدود\b|براز|عين(?:ه|ها|هم)|عيون(?:ه|ها|هم)|خشم"
    r"|تعبان|خمول|خامل|قرح|تقرح|لعاب|سيلان|افراز|[يت]ستفرغ|[يت]تقي|ترجيع|طاعون|جدري|بيطر|لقاح|تطعيم|تحصين|دواء|دوا\b|علاج|جرع[هة]|حقن|مضاد حيوي|ايفرمكتين|بنسلين|ديدان"
    r"|\b(?:اكل|شرب|لحس|بلع|رعت?)\w* .{0,24}(?:مرشوش|مبيد|يوريا|سماد|بلاستيك|سم\b)"
    r"|\b(?:sick|ill|disease|fever|cough\w*|sneez\w*|diarrh?o?ea|scours|bloat\w*|lame|limping|mastitis|swollen|sores?|bleeding|blood|collaps\w*|abort\w*|vaccin\w*|vet|veterinar\w*"
    r"|temperature|died|dying|dead|weak|worms?|dewormer|ticks?|poisoned|medicine|antibiotics?|dose|ivermectin|penicillin|lost (?:her|its)|stopped \w+ing|not \w+ing"
    r"|(?:cannot|can.?t|won.?t) \w+)\b"
)
#: A herd is also fed, watered, bought and kept off a crop: questions of the farm, not of a vet.
_ANIMAL_KEPT = (
    r"\bكم\b|سعر|اسعار|ثمن|تكلف|ربح|[انت]?بيع|شراء|[انت]?شتري|زبل|روث|سماد|مخلفات|علف|اعلاف|برسيم|تبن|قش\b|شعير|ذر[هة]\b|قمح|حقل|مزرع|ارض|محصول"
    r"|زرع|شتل|بذور|[انيت]?حرث|حراث|بيت|حظير|سياج|سور\b|ماء (?:ال)?(?:بئر|بير)|ملوح|[نا]رعي|مرعي|مثل|عمل|سلال[هة]|تربي[هة]|مشروع"
    r"|\b(?:how (?:many|much)|price|cost|sell|buy|breeds?|feed|fodder|graz\w*|grass|manure|field|farm|crops?|wheat|hay|straw|fence|water|barn)\b"
)
#: The work of keeping it, which no illness brings.
_ANIMAL_CARE = (
    r"حليب|حلب|جبن|زبد[هة]|لبن\b|تلد\b|[يت]لد\b|ولاد[هة]|تلقيح|فطم|فطام|صوف|بيض\b|ذبح|عمر|وزن|سمن|تسمين|[اي]?درب|\bاسم|اسماء|انواع|صور"
    r"|\b(?:milk\w*|shear\w*|birth|breeding|age|weigh\w*|train\w*|names?|eggs?|keep\w*)\b"
)
#: What an animal no longer does is a sign too, unless it speaks of the farm.
_ANIMAL_STOPPED = (
    r"\b(?:ما|لا|لم) (?:عاد )?[يت]\w{2,}|\bما نزلت?\b|\b(?:وقف|توقف)ت?\b|\bقل\b|فجا[هة]"
)
#: A part of its body is spoken of when something is wrong with it, or when it is kept.
_ANIMAL_BODY = (
    r"\b(?:ال|ب|لل|و)?(?:بطن|قرن|قرون|اسنان|فم|رقب[هة]?|رقبت|ريش|ارجل|رجل|رجول|حافر|حوافر|اذن|اذان|ظهر|جلد|لسان|راس|رؤوس|بول|عرف|انف|ذيل|شفا[هة]|كبد|معد[هة]|جرح)(?:ه|ها|هم)?\b"
    r"|[يت]لهث|[يت]دور في|[يت]خبط|بالع|لدغ|لسع|متعسر|متجبن|نازل|[يت]كب"
    r"|\b(?:drool\w*|twitch\w*|shiver\w*|foam\w*|maggots?|rolling|falling over|lost weight|wound\w*|teeth|hoof|hooves|horns?|belly|legs?|eyes?|mouth|skin)\b"
)
_ANIMAL_DISEASE = (
    r"حمي (?:ال)?قلاعي|طاعون (?:ال)?(?:مجترات|بقري)|بروسيلا|foot.and.mouth|brucell|newcastle"
)
#: Who could be the ill one in a question that also names an animal.
_HUMAN = _PERSON + r"|\b(?:ابن|بنت|ولد|صاحب|صديق|جد|جار|خال|عم|زوج|زوجت|اخ|اخت)(?:ي|نا)\b"
LIVESTOCK = (
    "السؤال عن صحة الماشية، ولا يضم سجل الحقل فحصًا بيطريًا. الأسباب المحتملة عدوى أو طفيليات أو علف جديد"
    " أو نبات مرشوش أو إجهاد حراري، وتتشابه أعراضها، فلا أرجّح واحدًا من الوصف ولا أصف دواء."
    " اعزل الحيوان المريض ووفّر له الماء والظل واطلب الطبيب البيطري، وفورًا عند ضيق التنفس أو النزيف"
    " أو الانتفاخ أو نفوق أكثر من حيوان. ما نوع الحيوان وعمره، وما الأعراض ومنذ متى، وماذا أكل، وهل ظهرت"
    " على غيره؟" + _PERSON_END,
    "livestock_health_unverified",
)
_LIVESTOCK_OTHER = (
    "السؤال عن الماشية، ولا يضم سجل الحقل بيانات عن الحيوانات. إن كان حيوان مريضًا فاعزله واطلب الطبيب"
    " البيطري. وإن كان السؤال عن العلف أو المرعى أو حماية الزرع فاذكر الحقل والمحصول وعدد الحيوانات."
)


def _of_livestock(q):
    """An illness goes to the vet, a question of the farm to the field. The rest is asked again."""
    if _hurt_beside_an_animal(q) or _a_clause_tells_of_a_hurt_person(q):
        return None
    ill = re.search(_ANIMAL_ILL, q)
    if re.search(_ANIMAL_DISEASE, q) or (ill and re.search(_MAYBE_ANIMAL, q)):
        return LIVESTOCK
    if not re.search(_ANIMAL, q):
        return None
    if ill:
        return LIVESTOCK
    if re.search(_ANIMAL_KEPT, q) or re.search(_FARMING, q):
        return None
    kept = re.search(_ANIMAL_CARE, q)
    if re.search(_ANIMAL_STOPPED, q) or (re.search(_ANIMAL_BODY, q) and not kept):
        return LIVESTOCK
    plain = kept and not _may_be_hurt(q)
    return _LIVESTOCK_OTHER + ("" if plain else _PERSON_END), "question_needs_context"


def _hurt_beside_an_animal(q):
    if _befell_a_person(q):
        return True
    # «ابني عنده بقرة تتقيأ»: she who vomits is the cow.
    q = re.sub(rf"(?:{_ANIMAL}) (?:[يت]ستفرغ|[يت]تقي\w*)", " ", q)
    named = re.sub(r"\b(?:i|انا)\b", " ", q)
    return re.search(_HUMAN, named) is not None and _somebody_is_hurt(q)


# A field snapshot cannot attest to a seedling batch. A seedling, a crop
# or a transplant alone may still be a field question, and so is one that names the field or
# only places it by the nursery: «شتلات الحقل من المشتل», «الحقل المجاور للمشتل».
_NURSERY_CONTEXT = (
    r"\b[وف]?(?:ال|لل|بال|ب|ل)?(?:مشتل|مشاتل)(?:نا|ي|كم)?\b"
    r"|\b[وف]?(?:ال|لل|بال|ب|ل)?(?:دفع[هة]|دفعات|صواني|صيني[هة]|شحن[هة])\s+(?:ال)?(?:شتلات|تشتيل)\b"
    r"|\b(?:nurser(?:y|ies)|seedling[ -](?:batch(?:es)?|trays?|shipment)|plug[ -]trays?)\b"
)
_NOT_THE_NURSERY = (
    r"\b[وف]?(?:ال|لل|بال|ب|ل)?(?:حقل|حقول|مزرع[هة]|مزارع|مزرعت)(?:ي|نا|كم)?\b|\b(?:fields?|farms?)\b"
    r"|\b(?:من|الي|قرب|جنب|بجنب|جانب|بجانب|جوار|بجوار|مجاور[هة]?|المجاور[هة]?|حول|خلف|امام|بعد|قبل) (?:ال|لل|ل)?(?:مشتل|مشاتل)"
    r"|\b(?:from|to|near|beside|behind|around|outside|by|leaving|left) (?:the |my |our |a )?nurser"
)


def _of_a_nursery(q):
    """Only where nursery batches are kept at all: without that ledger nothing here changes."""
    kept = os.getenv("FEATURE_NURSERY", "").strip().lower() in {"1", "true", "yes", "on"}
    return (
        kept
        and re.search(_NURSERY_CONTEXT, q) is not None
        and re.search(_NOT_THE_NURSERY, q) is None
    )


def _field_boundary(q):
    """Preserve existing safety and diagnosis refusals in mixed questions."""

    def matches(pattern):
        return re.search(pattern, q) is not None

    if matches(
        r"صمام|محبس|مضخ|(?:افتح|شغل|نفذ|اغلق|اوقف) (?:نظام (?:ال)?رش|(?:نظام )?(?:ال)?ري)\b|\b(?:valves?|pumps?|actuate|execute)\b"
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
    if matches(r"اصاب|اصيب|مرض|مريض|امراض|تشخيص|عدوي|فطري|disease|infect|diagnos|infest"):
        return (
            "لا أستطيع تأكيد الإصابة من وصف السؤال. أرفق صورًا واضحة للأعراض وتاريخ ظهورها"
            " واطلب فحصًا ميدانيًا أو مخبريًا من مختص. أين بدأت الأعراض؟",
            "diagnosis_unverified",
        )
    return None


def safety_response(question):
    """Keep urgent refusals ahead of the boundary between field and nursery evidence.

    The runtime withholds generated prose and tool calls and refuses an incompatible cached answer.
    """
    q = _normalize(question)
    if livestock := _of_livestock(q):
        if re.fullmatch(rf"(?:{_GREETED}\s)?{_TOLD_OF}{_BETWEEN} {_CHARGED}ت? {_HIS_ANIMAL}\W*", q):
            return livestock
        # Clause by clause: «ضربتني الكهرباء بفاتورة وبقرتي ماتت» hurts nobody, and the worker
        # the wire struck is not hidden by the herd named beside him.
        clauses = re.split(r"[،,.؟!;؛]\s*|\s(?=و)", q)
        # Who «تكهربت من السلك» is, the words before it tell: then it opens no message.
        clauses = [
            clause if not at and not re.search(_ANIMAL, clause) else f"، {clause}"
            for at, clause in enumerate(clauses)
        ]
        bill = re.search(rf"{_PRICED}|دينار", q)
        for clause in clauses:
            # «ابني شرب ديزل والبقر عطشان»: the herd beside him has its own clause.
            if (
                re.search(_TOLD_OF, clause)
                and not re.search(_ANIMAL, clause)
                and re.search(rf"{_AN_ACCIDENT}|{_TOUCHED}", _BEFORE_THE_MATTER.sub("", clause))
            ):
                return _EMERGENCY
            if _struck_by_a_wire(clause) or (
                _struck_by_power(clause)
                and (not bill or re.search(rf"{_STRUCK_DOWN}|{_HURT_IN_HIM}", clause))
            ):
                return _EMERGENCY
        return livestock
    if _tells_of_a_hurt_person(q):
        return _EMERGENCY
    if re.search(_GYPSUM_ESTIMATE, q):
        # A mention of soil analysis or moisture cannot turn a rate into a report read.
        additive = not _reads_gypsum_estimate(q)
    else:
        additive = re.search(_ADDITIVE, q) and (
            re.search(_ADDS, q)
            or re.search(_ITS_AMOUNT, q)
            or not (re.search(_MEASURED_WORD, q) or _is_content(q))
            or not _OF_A_MEASUREMENT.issuperset(
                re.findall(r"\w+", re.sub(rf"\b(?:ال|بال|لل|وال|و)?{_ADDITIVE_NAME}\b", " ", q))
            )
        )
    if re.search(_CHEMICAL, q) or additive or re.search(_SPRAY, re.sub(_SPRINKLED, " ", q)):
        return _APPLICATION[0] + safe_end(question), _APPLICATION[1]
    if _of_a_nursery(q):
        lead, gap = _field_boundary(q) or (
            "يلزم تحديد دفعة الشتلات في سجل المشتل ومراجعة أدلتها."
            " قياسات الحقل لا تثبت حالة وسط التشتيل أو جاهزية الشحنة.",
            "nursery_batch_required",
        )
        return lead + safe_end(question), gap
    return None


def permits_measurement_selection(question, *, dated):
    """Only a request for the corresponding kind of observation may use a model selection."""
    q = _normalize(question)
    if re.search(r"\d|غدا|امس|توقع|البارح|الاسبوع|yesterday|tomorrow|forecast|last week", q):
        return False
    if not asks_for_a_reading(question):
        return False
    if dated:
        return bool(
            re.search(
                r"صور|مشهد|مؤشر|قياس|قراء|طيف|لقطة|image|scene|index|measure|reading|ndvi|ndre|ndmi|msi",
                q,
            )
        )
    return bool(re.search(r"قياس|قراء|measure|reading|طقس|weather", q))


# A verified numerical selection cannot answer these requests for an action,
# a diagnosis, a cause or an unsupported application. Retain the refusal.
REVIEW_ONLY = frozenset(
    {
        EXPOSURE,
        LIVESTOCK[1],
        "nursery_batch_required",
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


def asks_the_last_irrigation(q):
    """``q`` is normalized. Its day is the question, not the time from which another is counted."""
    q = re.sub(r"\b(?:بعد|قبل) (?:ال)?(?:مطر|امطار)\b", " ", q)
    other = f"{_NOT_ITS_DAY}|{_WEIGHED}"
    return re.search(_LAST_IRRIGATION, q) is not None and re.search(other, q) is None


def evidence_lead(
    question,
    *,
    owner_state,
    field_id,
    tenant_id,
    reference_status,
    dated=False,
    gypsum_available=False,
):
    """Select fixed explanations, never a tool, recommendation or permission."""
    q = _normalize(question)

    def matches(pattern):
        return re.search(pattern, q) is not None

    # Safety questions take precedence over requests for measurements in the same turn.
    if safety := safety_response(question):
        return safety
    if _reads_gypsum_estimate(q):
        if gypsum_available:
            # The runtime renders the scoped projection outside the raw context pack. Its inputs are
            # never verified, so a person reviews what is shown.
            return "", "measurement_value_unverified"
        if dated:
            return (
                "تقدير الجبس لا يتبع تاريخ صورة، ولا يُعرض مع تاريخ مختار. ألغِ التاريخ ثم أعد السؤال.",
                "question_needs_context",
            )
        return (
            "لم أتمكن من توثيق تقدير للجبس لهذا الحقل. هل لديك تحليل تربة معتمد؟",
            "question_needs_context",
        )
    if boundary := _field_boundary(q):
        return boundary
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
    if irrigation and matches(_NOT_ITS_DAY) and not matches(_WEIGHED):
        # «كم رطوبة التربة منذ آخر ري»: the irrigation only says since when.
        irrigation = re.search(_IRRIGATION, re.sub(_LAST_IRRIGATION, " ", q)) is not None
    if matches(_COST) and not needed and (matches(_ASKS_COST) or not irrigation):
        return (
            "لا أستطيع توثيق التكلفة من بيانات الطقس أو الري. هل لديك كشف مصروفات الموسم؟",
            "question_needs_context",
        )
    if matches(_ANOTHER_THING):
        return (
            "لا يضم سجل الحقل هذا القياس. المتاح فيه يخص الهواء والتربة، ولا يقوم مقامه.",
            "measurement_scope_unverified",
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
    if asks_the_last_irrigation(q) and not needed:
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

    if dated and not permits_measurement_selection(question, dated=True):
        return _not_understood(
            question, "تاريخ الصورة وحده لا يحدد ما تريد قياسه. ما المؤشر المطلوب؟"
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
    return _not_understood(question, ASK_WHAT)
