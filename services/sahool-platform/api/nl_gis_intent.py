"""api/nl_gis_intent.py — مُحلّل نيّة لاستعلامات GIS باللغة الطبيعيّة (read-only، #9)

**لا توليد SQL ولا نموذج لُغويّ حُرّ.** هذه طبقة تصنيف حتميّة نقيّة تحوّل نصّ المستخدم
العربيّ إلى **نيّة من قائمة مغلقة** (whitelist) + خانات (slots) مُستخلَصة بحُرّاس صريحة.
أيّ نصّ لا يطابق نيّة معروفة ⇒ ``unsupported`` (لا تخمين، لا استدعاء عشوائيّ). النيّة
المعروفة يُترجمها الموجِّه لاحقاً إلى **استدعاء قراءة فقط لمصدر موجود** — لا إنشاء/تعديل/
حذف، لا أوامر، لا SQL حُرّ.

النيّات المدعومة (المرحلة الأولى — 3 فقط):
  • ``ndvi_drop``     — حقول انخفض مؤشّر NDVI فيها أكثر من عتبة٪ (من raster-service).
  • ``alert_filter`` — حقول (محصول/منطقة) لديها تنبيه نشط من نوع‑ما (من alerts ⋈ fields).
  • ``irrigation_gap`` — حقول لم تُروَ منذ N يوم (من irrigation_schedules.last_run_at).

**الصدق**: الخانات مُستخلَصة من النصّ فقط (لا قيم مُختلقة)؛ غياب خانة ⇒ افتراض مُوثَّق
أو طلب توضيح. الثقة المنخفضة ⇒ ``unsupported`` مع سبب صريح — لا تنفيذ ظنّيّ.

نقيّ حتميّ (لا قاعدة، لا I/O، لا شبكة) — قابل للاختبار offline؛ يستهلكه ``routers/nl_gis``.
"""

from __future__ import annotations

import re

# عتبة NDVI الافتراضيّة (٪) إن لم يذكرها المستخدم — مُوثَّقة لا مُختلقة.
_DEFAULT_NDVI_DROP_PCT = 15.0
# فجوة الريّ الافتراضيّة (أيّام) إن لم تُذكر.
_DEFAULT_IRRIGATION_GAP_DAYS = 5

# خرائط مفردات عربيّة → قيم مجال القاعدة (CHECK constraints الفعليّة).
_ALERT_TYPE_TERMS: dict[str, tuple[str, ...]] = {
    "heat_stress": ("حرارة", "حراري", "حر", "إجهاد حراري", "اجهاد حراري", "موجة حر"),
    "low_moisture": ("رطوبة", "جفاف", "عطش", "نقص ماء", "نقص الماء"),
    "heavy_rain": (
        "أمطار الغزيرة",
        "امطار الغزيرة",
        "مطر الغزير",
        "مطر",
        "أمطار غزيرة",
        "امطار غزيرة",
        "أمطار",
        "امطار",
        "سيول",
        "غزير",
    ),
    "disease_risk": ("مرض", "أمراض", "امراض", "إصابة", "اصابة", "فطر", "آفة", "افة"),
    "frost_risk": ("صقيع", "تجمّد", "تجمد", "برد قارس"),
}

# محاصيل معروفة (تُطابَق كنصّ LIKE على fields.crop — لا تلفيق، النصّ كما ورد).
_CROP_TERMS: tuple[str, ...] = (
    "قمح",
    "شعير",
    "ذرة",
    "طماطم",
    "بطاطس",
    "بطاطا",
    "خضروات",
    "خضار",
    "بصل",
    "بن",
    "عنب",
    "رمان",
    "مانجو",
)

# مناطق/محافظات معروفة (تُطابَق على fields.gov).
_REGION_TERMS: tuple[str, ...] = (
    "الجوف",
    "البيضاء",
    "رداع",
    "صنعاء",
    "مأرب",
    "مارب",
    "ذمار",
    "إب",
    "اب",
    "تعز",
    "الحديدة",
    "حضرموت",
    "عتمة",
    "ذي السفال",
    "الرياشية",
)

# كلمات دالّة على كلّ نيّة (لكشف النيّة).
_NDVI_TERMS = ("ndvi", "إن دي في", "الغطاء النباتي", "الغطاء الأخضر", "الإخضرار", "الاخضرار")
_DROP_TERMS = ("انخفض", "انخفضت", "انخفاض", "تراجع", "تراجعت", "نقص", "هبط", "هبوط", "تدهور")
_IRRIGATION_TERMS = ("ري", "ريها", "ترويه", "ترو", "تروى", "تسق", "تسقى", "سقي", "سقيها", "روي")
_GAP_TERMS = ("لم", "منذ", "متأخر", "متأخرة", "تأخر", "فجوة")
_ALERT_TERMS = ("تنبيه", "تنبيهات", "إنذار", "انذار", "تحذير", "إشعار", "اشعار")

# Only neutral words may remain after consuming the intent and its slots.
# Unknown names, directions, time windows and negations must never disappear.
_COMMON_WORDS = frozenset(
    "اعرض أعرض أظهر اظهر أرني ارني وريني أريد اريد وين فين ايش هي أي اي هل لي كل جميع "
    "حقول الحقول حقولي لحقول للحقول بحقول بالحقول في فيها التي اللي لديها عندها بها "
    "محصول المحصول محافظة بمحافظة منطقة بمنطقة فقط من فضلك".split()
)
_PERCENT = re.compile(r"(?<![\d.,،٬+−-])(\d+(?:\.\d+)?)\s*(?:%|بالمئة|بالمائة|في المئة|في المائة)")
_DAYS = re.compile(r"(?<![\d.,،٬+−-])(\d{1,5})\s*(?:يوم|يوما|أيام|ايام)(?!\w)")


def _normalize(text: str) -> str:
    cleaned = re.sub(r"[ً-ْـ]", "", (text or "").lower()).replace("٪", "%").replace("٫", ".")
    return " ".join(cleaned.split())


def _consume(text: str, terms: tuple[str, ...]) -> tuple[str, set[str]]:
    """Match entire words with Arabic clitics; keep all distinct values, never just the first."""
    found = set()
    for term in terms:
        pattern = r"(?<!\w)(?:[وف]?[بكل]?(?:ال)?|[وف]?لل)" + re.escape(term) + r"(?!\w)"
        text, count = re.subn(pattern, " ", text)
        if count:
            found.add(term)
    return text, found


def _unknown(text: str, allowed: str) -> bool:
    words = set(re.sub(r"[؟?،,.!]", " ", text).split())
    return bool(words.difference(_COMMON_WORDS, allowed.split()))


def _decline(reason: str) -> dict:
    return {
        "intent": "unsupported",
        "slots": {},
        "confidence": 0.0,
        "supported": False,
        "reason_ar": reason,
    }


def parse_nl_intent(text: str) -> dict:
    """يصنّف نصّاً عربيّاً إلى نيّة GIS مغلقة + خانات — حتميّ نقيّ، read-only.

    يعيد قاموساً: ``intent`` (ndvi_drop|alert_filter|irrigation_gap|unsupported)،
    ``slots`` (خانات مُستخلَصة)، ``confidence`` (0..1)، ``supported`` (bool)،
    و``reason_ar`` عند عدم الدعم. لا يستدعي شيئاً ولا يلمس قاعدة — مجرّد تصنيف.

    قواعد الصدق: الخانات من النصّ فقط؛ غيابها ⇒ افتراض مُوثَّق (عتبة 15٪/فجوة 5 أيّام)
    لا قيمة مُختلقة. النصّ بلا نيّة معروفة ⇒ unsupported (لا تخمين، لا SQL حُرّ).
    """
    t = _normalize(text)
    t = re.sub(r"^ما (?=(?:هي |الحقول|حقول|التنبيهات|تنبيهات))", "", t)
    if not t:
        return {
            "intent": "unsupported",
            "slots": {},
            "confidence": 0.0,
            "supported": False,
            "reason_ar": "استعلام فارغ — اكتب طلباً مثل «اعرض حقول القمح التي لديها تنبيه حرارة».",
        }

    rest, crops = _consume(t, _CROP_TERMS)
    rest, regions = _consume(rest, _REGION_TERMS)
    if len(crops) > 1 or len(regions) > 1:
        return _decline("حدّد محصولاً واحداً ومنطقة واحدة لكل طلب.")
    crop = next(iter(crops), None)
    region = next(iter(regions), None)
    rest, ndvi = _consume(rest, _NDVI_TERMS)
    rest, alerts = _consume(rest, _ALERT_TERMS)
    rest, irrigation = _consume(rest, _IRRIGATION_TERMS)
    if not region and re.search(r"(?<!\w)(?:ب?محافظة|ب?منطقة)(?!\w)", rest):
        return _decline("حدّد اسم منطقة معروفة.")
    if not crop and re.search(r"(?<!\w)(?:ال)?محصول(?!\w)", rest):
        return _decline("حدّد اسم محصول معروف.")
    if sum(map(bool, (ndvi, alerts, irrigation))) > 1:
        return _decline("اطلب نوع استعلام واحداً في كل مرة.")

    if ndvi:
        rest, drop = _consume(rest, _DROP_TERMS)
        if not drop:
            return _decline("اذكر انخفاض مؤشر الغطاء النباتي.")
        match = _PERCENT.search(rest)
        pct = float(match[1]) if match else None
        if match:
            rest = rest[: match.start()] + " " + rest[match.end() :]
        if (pct is not None and not 0 <= pct <= 100) or (pct is None and "نسبة" in rest):
            return _decline("حدّد نسبة انخفاض واحدة بين 0 و100٪.")
        rest, strict = re.subn(r"(?<!\w)(?:أكثر|اكثر|أكبر|اكبر) من(?!\w)", " ", rest)
        if strict and pct is None:
            return _decline("حدّد نسبة الانخفاض المطلوبة.")
        if _unknown(rest, "مؤشر المؤشر لمؤشر لمؤشرها نسبة بنسبة بمقدار عن"):
            return _decline(
                "المقارنة بين آخر رصدين فقط؛ حدّد محصولاً ومنطقة معروفين دون اتجاه أو فترة إضافية."
            )
        slots = {
            "threshold_pct": pct if pct is not None else _DEFAULT_NDVI_DROP_PCT,
            "threshold_is_default": pct is None,
            "crop": crop,
            "region": region,
        }
        if strict:
            slots["strict_threshold"] = True
        return {
            "intent": "ndvi_drop",
            "slots": slots,
            "confidence": 0.9,
            "supported": True,
        }

    # ٢) «منذ» وحدها تصف مدةً ولا تثبت انقطاع الري.
    if irrigation:
        rest, gap = _consume(rest, _GAP_TERMS)
        if not gap.difference({"منذ"}):
            return _decline("حدّد انقطاع الري أو تأخّره.")
        match = _DAYS.search(rest)
        days = int(match[1]) if match else None
        if match:
            # «كل ٣ أيام» تكرار، بخلاف «كل الحقول».
            if re.search(r"(?<!\w)كل\s*$", rest[: match.start()]):
                return _decline("حدّد مدة انقطاع الري، لا تكرار الجدول.")
            rest = rest[: match.start()] + " " + rest[match.end() :]
        if "منذ" in gap and days is None:
            return _decline("حدّد مدة انقطاع الري بالأيام.")
        if days == 0 or _unknown(rest, "مؤخرا يتم عن"):
            return _decline("حدّد عدد أيام صحيحاً موجباً دون قيود أخرى غير مدعومة.")
        slots = {
            "days": days if days is not None else _DEFAULT_IRRIGATION_GAP_DAYS,
            "days_is_default": days is None,
            "crop": crop,
            "region": region,
        }
        return {
            "intent": "irrigation_gap",
            "slots": slots,
            "confidence": 0.85 if days is not None else 0.7,
            "supported": True,
        }

    # ٣) تصفية تنبيهات — كلمة تنبيه (+ نوع/محصول/منطقة اختياريّة).
    if alerts:
        types = set()
        for value, terms in _ALERT_TYPE_TERMS.items():
            rest, matched = _consume(rest, tuple(sorted(terms, key=len, reverse=True)))
            if matched:
                types.add(value)
        if len(types) > 1 or _unknown(rest, "عن خطر مخاطر نشط نشطة النشطة النشط إجهاد اجهاد"):
            return _decline("حدّد نوع تنبيه واحداً ومنطقة معروفة؛ المتاح هو التنبيهات النشطة فقط.")
        alert_type = next(iter(types), None)
        slots = {
            "alert_type": alert_type,  # None ⇒ كلّ الأنواع النشطة
            "crop": crop,
            "region": region,
        }
        # ثقة أعلى كلّما توفّر مُرشِّح (نوع/محصول/منطقة).
        filled = sum(1 for v in (alert_type, crop, region) if v)
        return {
            "intent": "alert_filter",
            "slots": slots,
            "confidence": min(0.95, 0.6 + 0.12 * filled),
            "supported": True,
        }

    # غير مدعوم: لا نيّة معروفة ⇒ نرفض صراحةً (لا تخمين، لا تنفيذ).
    return {
        "intent": "unsupported",
        "slots": {"crop": crop, "region": region},
        "confidence": 0.0,
        "supported": False,
        "reason_ar": (
            "لم أتعرّف على طلب مدعوم. النيّات المتاحة (قراءة فقط): انخفاض NDVI بنسبة، "
            "تصفية الحقول بتنبيه نشط، أو حقول لم تُروَ منذ مدّة. أعد الصياغة بإحداها."
        ),
    }


# قائمة النيّات المدعومة (whitelist) — يستعملها الموجِّه للتحقّق قبل أيّ تنفيذ.
SUPPORTED_INTENTS: frozenset[str] = frozenset({"ndvi_drop", "alert_filter", "irrigation_gap"})
