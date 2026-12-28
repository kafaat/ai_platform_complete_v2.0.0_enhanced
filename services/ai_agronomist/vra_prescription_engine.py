"""VRA Prescription Engine (V62) — proposal-only variable-rate prescription planner.

This module converts approved/proposed productivity zones and soil-sampling/lab evidence
into a confirmable VRA prescription proposal. It deliberately does **not** persist maps,
export machine files, or schedule operations. The write/export step remains a separate
high-risk approval action through ``create_prescription_map``.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

from shared.soil_sampling_guidance import (
    OLSEN_P_DEFICIENT_BELOW_MG_KG,
    OLSEN_P_METHOD_CODES,
    sample_currency_limitation,
)

try:
    from .evidence_contract import evaluate_machine_readiness
    from .field_boundary_ai import area_ha_for_bbox, normalize_bbox
    from .productivity_zones import bbox_from_polygon
    from .soil_sampling_planner import _FULL_PANEL_ANALYTES, polygon_area_ha
except ImportError:  # direct spec import used by legacy unit guards
    from services.ai_agronomist.evidence_contract import (  # type: ignore
        evaluate_machine_readiness,
    )
    from services.ai_agronomist.field_boundary_ai import (  # type: ignore
        area_ha_for_bbox,
        normalize_bbox,
    )
    from services.ai_agronomist.productivity_zones import bbox_from_polygon  # type: ignore
    from services.ai_agronomist.soil_sampling_planner import (  # type: ignore
        _FULL_PANEL_ANALYTES,
        polygon_area_ha,
    )

_ALLOWED_PRODUCTS = {"fertilizer", "lime", "seed", "irrigation"}
# The one canonical rate unit per product. The caller's base rate is read in this unit; a
# caller unit that differs is rejected, never relabelled. No product has a default rate.
_DEFAULT_UNITS = {
    "fertilizer": "kg_ha",
    "lime": "t_ha",
    "seed": "seeds_m2",
    "irrigation": "mm",
}
_UNIT_AR = {"kg_ha": "كغ/هكتار", "t_ha": "طن/هكتار", "seeds_m2": "بذرة/م²", "mm": "مم"}
# Input checks, not agronomic recommendations: a larger base rate is a typing or unit error.
_MAX_BASE_RATE_INPUT = {
    "fertilizer": 100_000.0,
    "lime": 100.0,
    "seed": 10_000.0,  # per m2: above the densest fine-seeded crops, below any rate per hectare
    "irrigation": 1_000.0,
}
_CLASS_RATE_FACTOR = {"high": 1.0, "medium": 0.82, "low": 1.16}
# A fertilizer rate means nothing without its basis: 120 "kg/ha" of urea (46 % N)
# and of ammonium nitrate (34 % N) differ by 35 % in nitrogen. Fertilizer VRA
# therefore takes one explicit basis and never a default rate:
#   - nutrient basis: ``nutrient`` (oxide convention N / P2O5 / K2O),
#     ``nutrient_rate`` (kg nutrient/ha) and ``product_grade_pct`` (% of that
#     nutrient in the product); product kg/ha = nutrient / (grade / 100), once;
#   - product basis: ``rate_basis="product"``, ``base_rate`` (kg product/ha) and
#     ``product_ref`` naming the product.
# Every fertilizer zone carries ``rate_basis="product"`` (what ``rate`` means)
# plus the product reference/grade and, when known, the nutrient rate.
_FERTILIZER_NUTRIENTS = {"n": "N", "p2o5": "P2O5", "k2o": "K2O"}
# Analyte names a soil lab record must carry (numerically) to count as lab evidence.
_LAB_ANALYTES = {a.lower() for a in _FULL_PANEL_ANALYTES}
# G9 — the lab owner stores numeric analytes under these names (sahool-platform
# ``lab_store.soil_result_analytes``); its approved results arrive with them unchanged.
_LAB_ANALYTES |= {
    "ec_dsm",
    "organic_matter_pct",
    "nitrogen_mg_kg",
    "phosphorus_mg_kg",
    "potassium_mg_kg",
    "cec_cmol_kg",
    "calcium_carbonate_pct",
    "sand_pct",
    "silt_pct",
    "clay_pct",
}
# F-SN-01 — approval of a measurement is not approval of its suitability for an action.
# An approved owner result supports a product only when its analyte is evidence *for that
# product*, in the owner's canonical unit (``lab_store.soil_result_analytes``) and, where
# the platform's thresholds are method-calibrated, by that method. ``None`` = any method.
# Nitrogen and potassium have no method policy here (total N/K cannot be told apart from
# mineral/exchangeable forms), so they do not support a fertilizer rate. No soil-lab
# analyte determines a seeding rate.
_PRODUCT_LAB_EVIDENCE: dict[str, dict[str, tuple[str, frozenset[str] | None]]] = {
    "fertilizer": {"phosphorus_mg_kg": ("mg/kg", OLSEN_P_METHOD_CODES)},
    "lime": {"ph": ("1", None)},
    "irrigation": {
        "sand_pct": ("%", None),
        "silt_pct": ("%", None),
        "clay_pct": ("%", None),
        "organic_matter_pct": ("%", None),
    },
    "seed": {},
}
# A result can also be evidence *against* the dose, so the value itself is read, not only its
# presence. Values outside the physical range are never evidence (a pH of 0 is a missing
# value). An Olsen-P at or above the platform's deficiency threshold does not support a
# phosphorus dose, and a soil whose pH is not acid (>= 7, by definition) is never limed.
_PERCENT_RANGE = (0.0, 100.0)
_NEUTRAL_PH = 7.0
_IMPOSSIBLE = "impossible_value"
_NOT_RELEVANT = "analyte_not_relevant_to_product"
_OTHER_ANALYTES_LISTED = 10  # what one sample can add beside the analyte the dose needs
_P_NOT_DEFICIENT = "phosphorus_not_deficient"
_PH_NOT_ACID = "ph_not_acid"
_DETAILS_MISSING = "phosphorus_product_details_missing"
_GRADE_MISMATCH = "phosphorus_product_grade_mismatch"
_RESULTS_INCOMPLETE = "lab_results_incomplete"
_RESULTS_UNREADABLE = "lab_results_unreadable"
_OVERRULED = "overruled_by_conflicting_result"
# A zone with one of these gets no lab support. An impossible value counts: 75 for a pH is
# more likely a mistyped 7.5 than no measurement.
_AGAINST_DOSE = {_IMPOSSIBLE, _P_NOT_DEFICIENT, _PH_NOT_ACID}
_MAX_ZONES = 12
_RESULTS_DESCRIBED = 3  # in one message; the rest are counted
# W0-12 — the only source of lab support: an evidence-context block built by the server
# from the lab owner's approved results. ``soil_lab_results`` is written by
# sahool-platform only (docs/architecture/db_ownership.yml).
_OWNER_LAB_BLOCK = "approved_soil_lab"
_LAB_RESULT_OWNER = "sahool-platform"
# Tool parameters the model may send that used to grant lab support; now ignored.
_MODEL_LAB_PARAMS = ("lab_results", "soil_lab_results")
_LIME_RATIONALE_AR = "تحليل الحموضة يثبت أن التربة حامضية فقط؛ المعدل كما ورد في الطلب بلا تعديل."
_LOW_ZONE_RATIONALE_AR = {
    True: "تحليل أولسن يبيّن نقص الفوسفور في هذه المنطقة؛ الزيادة المقترحة تحتاج مراجعة مهندس زراعي.",
    False: "لم يثبت نقص العنصر في هذه المنطقة؛ لا زيادة لمجرد انخفاض الإنتاجية.",
}
_BLOCK_MESSAGE_AR = {
    "lime_must_be_requested_as_lime": (
        "اسم المنتج أو نوعه يحمل كلمة تدل على الجير، لكنه غير مطلوب بنوع المنتج «جير». هل هو جير؟ "
        "إن كان جيراً فاطلبه بنوع المنتج جير (lime) وبمعدل بالطن/هكتار. وإن لم يكن جيراً فاذكر "
        "اسم المنتج دون هذه الكلمة. طلب التقدير لا يغيّر ذلك."
    ),
    "phosphorus_analysis_shows_no_deficiency": (
        "تحليل الفوسفور المعتمد يبيّن أن الفوسفور غير ناقص، فلا يدعم هذه الجرعة. "
        "لا تُعرض الجرعة إلا تقديراً يطلبه المستخدم صراحةً ويراجعه مهندس زراعي."
    ),
    "soil_ph_not_acid": (
        "تحليل الحموضة المعتمد يبيّن أن التربة غير حامضية (pH ≥ 7) في منطقة أو أكثر؛ لا يُقترح "
        "الجير لها، ولا يغيّر طلب التقدير ذلك. اطلب الوصفة للمناطق الحامضية وحدها."
    ),
    "missing_acid_soil_ph_result": (
        "لا يُقترح الجير دون نتيجة pH معتمدة ومؤهّلة تثبت أن التربة حامضية في كل منطقة من "
        "الوصفة؛ طلب التقدير لا يكفي."
    ),
    "missing_lab_results_or_estimation_consent": (
        "لا نتيجة مختبر معتمدة تدعم هذه الجرعة في كل المناطق. أضف نتيجة مؤهّلة، أو اطلب "
        "صراحةً تقديراً يراجعه مهندس زراعي."
    ),
    "phosphorus_product_details_required": (
        "تحليل الفوسفور يبيّن نقصاً، لكن بيانات السماد لا تكفي لربطه بالجرعة."
    ),
    _RESULTS_INCOMPLETE: (
        "للحقل نتائج مختبر معتمدة، لكن عددها أكبر مما يُقرأ في طلب واحد فلم تصل كلها. قد تكون "
        "الغائبة هي التي تمنع الجرعة، فلا يُبنى على الباقي. راجع نتائج الحقل كلها مع مهندس زراعي."
    ),
    _RESULTS_UNREADABLE: "تعذّرت قراءة نتائج المختبر المعتمدة لهذا الحقل؛ أعد المحاولة لاحقاً.",
    "ambiguous_zone_identity": (
        "معرّفات المناطق ناقصة أو مكررة، فلا يمكن ربط نتائج المختبر بمناطقها."
    ),
    "more_zones_than_supported": "عدد المناطق أكبر مما تغطيه الوصفة الواحدة؛ قسّمها.",
    **dict.fromkeys(
        (
            "fertilizer_rate_basis_required",
            "product_basis_incomplete",
            "nutrient_basis_incomplete",
        ),
        "معدل السماد غير مكتمل. اذكر اسم المنتج ومعدله بالكغ/هكتار، أو العنصر (N أو P2O5 أو K2O) "
        "ومعدله ونسبته في المنتج.",
    ),
    "unit_mismatch_for_product": "وحدة المعدل لا تطابق المنتج.",
    "product_name_is_not_a_short_text": "اسم المنتج ونوعه وعنصره نصوص قصيرة، لكل حقل اسم واحد.",
    "missing_productivity_zones": (
        "لا توجد مناطق إنتاجية للحقل في الطلب. أنشئ مناطق الإنتاجية واعتمدها أولاً."
    ),
    "unclassified_productivity_zones": (
        "منطقة أو أكثر بلا فئة إنتاجية. حدد لكل منطقة فئتها: مرتفعة أو متوسطة أو منخفضة."
    ),
    "invalid_product_grade_pct": (
        "نسبة العنصر في السماد غير صحيحة؛ يجب أن تكون أكبر من 0 ولا تتجاوز 100٪."
    ),
    "conflicting_rate_basis": (
        "ذُكر للسماد معدلان: معدل المنتج ومعدل العنصر. اذكر واحداً منهما فقط."
    ),
    "unsupported_nutrient_basis": "العنصر المعلن غير مدعوم. المدعوم: N أو P2O5 أو K2O.",
    "unsupported_rate_basis": (
        "أساس معدل السماد غير مفهوم. حدد هل المعدل للمنتج نفسه أم للعنصر الغذائي."
    ),
    "base_rate_required": (
        "المعدل الأساسي غير محدد. لا يفترض النظام معدلاً من عنده؛ يحدده مهندس زراعي."
    ),
}
# Why an approved result did not support the dose, as told to the person.
_REASON_AR = {
    _NOT_RELEVANT: "تحاليل أخرى لا تخص هذا المنتج",
    _IMPOSSIBLE: "قيمة غير ممكنة فيزيائياً؛ راجع المختبر",
    _P_NOT_DEFICIENT: "الفوسفور غير ناقص",
    _PH_NOT_ACID: "التربة غير حامضية",
    _DETAILS_MISSING: "بيانات السماد ناقصة",
    _GRADE_MISMATCH: "النسبة المعلنة لا تطابق تركيبة السماد في اسمه",
    "declared_nutrient_is_not_p2o5": "العنصر المعلن للجرعة ليس P2O5، ونتيجة الفوسفور لا تدعم غيره",
    "product_is_not_phosphorus_only": (
        "السماد المسمّى يحمل عناصر غير الفوسفور، ونقص الفوسفور لا يثبت الحاجة إليها"
    ),
    "unit_not_comparable": "وحدة النتيجة غير مطابقة",
    "method_not_calibrated": "طريقة التحليل ليست الطريقة التي عويرت عليها حدود المنصة (Olsen)",
    "sample_depth_unknown": "عمق العينة غير معلن",
    "sample_collection_date_unknown": "تاريخ العينة غير معروف",
    "sample_dated_in_future": "تاريخ العينة في المستقبل",
    "sample_older_than_current_advice_policy": "العينة قديمة",
    "invalid_lab_zone": "منطقة العينة غير محددة",
    _RESULTS_INCOMPLETE: "نتائج الحقل لم تصل كلها، وقد تكون الغائبة هي التي تمنع الجرعة",
    _OVERRULED: "تعارضها نتيجة أخرى في المنطقة نفسها",
}
_CLASS_RATIONALE_AR = {
    "high": "منطقة إنتاجية مرتفعة؛ تُحافظ الوصفة على المعدّل الأساسي مع مراقبة عدم الإفراط.",
    "medium": "منطقة إنتاجية متوسطة؛ تُستخدم جرعة محافظة حتى تظهر نتائج مختبر أدق.",
    "low": "منطقة إنتاجية منخفضة؛ تُرفع الجرعة نسبياً فقط إذا كان الهدف علاج نقص مثبت أو تقديري مقبول.",
}


def _available_export_formats() -> list[str]:
    """Advertised machine-export formats (V62.1 adapters); export stays approval-gated."""
    try:
        from .prescription_export_adapters import available_formats

        return available_formats()
    except Exception:  # noqa: BLE001 — تعذّر استيراد المحوّلات ⇒ الحدّ الأدنى الآمن
        return ["geojson"]


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _plain_text(value: Any) -> str:
    """``value`` for matching only: one spelling of digits, dashes, letters and spaces."""
    out: list[str] = []
    for char in unicodedata.normalize("NFKC", str(value or "")).casefold():
        category = unicodedata.category(char)
        if category in {"Cf", "Mn"}:  # zero-width marks and Arabic vowel signs
            continue
        if category == "Nd":
            char = str(unicodedata.digit(char))
        elif category == "Pd" or char == "\u2212":
            char = "-"
        out.append(char)
    text = "".join(out).translate(str.maketrans("أإآىة٫", "ااايه."))
    text = re.sub(r"(?<=\d)ـ(?=\d)", "-", text).replace("ـ", "")
    return " ".join(text.split())


# Words that make a name a liming material. Gypsum (calcium sulfate) is not one.
_LIMING_NAME = re.compile(
    r"""\b(?:ag|agri|quick|hydro)?lime(?:stone)?(?![^\W\d])|\bliming\b|\bdolom|\bcalcite\b|\bcalcitic\b
    |\bca\ ?co\ ?3\b|\bca\ ?mg\ ?\(?\ ?co\ ?3|\bca\ ?\(\ ?oh\ ?\)\ ?2|\bca\ ?oh\ ?2\b
    |\bcalcium\ (?:magnesium\ )?(?:carbonate|oxide|hydroxide)\b|\bchalk\b|\bmarl\b
    |\b(?:و|ب|ف|ك)?(?:ال|لل|ل)?(?:جير|كلس)(?:ا|ي|يه)?(?![^\W\d])|دولو?م(?:اي|ي|ا)ت|\b(?:ال)?نوره\b
    |\b(?:ال|لل)?لايم(?:\ ?ستون)?\b
    |(?:كا?ربونات|او?كسيد|ها?يدروكسيد)\ (?:ال)?كالسيوم
    |كالسيوم\ (?:ال)?(?:كا?ربونات|او?كسيد|ها?يدروكسيد)""",
    re.VERBOSE,
)
# Phrases where such a word names the soil, the crop, a disorder or another product. "Lime
# soil" stays when another noun follows it: "lime soil conditioner" is a liming material.
_NOT_LIMING_PHRASE = re.compile(
    r"""\blime\ sul(?:ph|f)ur\b|\b(?:sul(?:ph|f)|phosph)ates?\ of\ lime\b|\bnitro\ ?chalk\b
    |\blime\ ?free\b|\b(?:free\ of|without|no)\ lime\b
    |\blime\ induced\b|\blime\ chlorosis\b|\blime\ green\b|\blimestone\ soils?\b
    |\b(?:for|on|in|to)\ lime(?:stone)?\ (?:soils?|crops?)\b
    |\blime\ (?:soils|crops|trees?|orchards?|fruits?|seedlings?|rootstocks?|seeds?)\b
    |\b(?:key|persian|tahiti|citrus)\ lime\b
    |\b(?:خال(?:ي|يه)?\ من|بدون|بلا)\ (?:ال)?(?:جير|كلس)\b
    |\b(?:لل|ال|ل)?(?:تربه|ترب|اراضي|ارض)\ (?:ال)?(?:جيريه|كلسيه)\b
    |\b(?:ال|لل|ل)?(?:اصفرار|شحوب|كلوروز)\ (?:ال)?(?:جيري|كلسي)\b
    |(?:كبريتات|فوسفات|معالجه|مذيب|ازاله|ضد)\ (?:ال)?(?:جير|كلس)\b
    |\b(?:ال|لل|ل)?(?:اشجار|شجر|شتلات|بذور|ليمون|ثمار)\ (?:ال)?لايم\b""",
    re.VERBOSE,
)
# Fertilizers whose trade names say lime: nitrate of lime is calcium nitrate, limestone
# ammonium nitrate is CAN, lime nitrogen is calcium cyanamide.
_LIME_NAMED_FERTILIZER = re.compile(
    r"nitrate|ني?ترات|saltpet|\blime nitrogen\b|cyanamid|سيا?نا?ميد|superphosph|سوبر ?فو?سف"
)
_NITRATE_FREE = re.compile(
    r"\bnitrates? free\b|\b(?:free of|without|no) nitrates?\b"
    r"|\b(?:خال(?:ي|يه)? من|بدون|بلا) (?:ال)?ني?ترات\b"
)
# "5-10-15 t/ha" or "10-20-40 mesh" is an amount or a size, not a grade.
# The numbers are found first and as a whole, then what follows them: one pattern for both begins
# again at every digit of a long number.
_NUMBERS = re.compile(r"\d[\d.]*(?:[-:]\d[\d.]*)*")
_ITS_UNIT = re.compile(r"\s*(?:[%٪]|(?:mesh|kg|t|tons?|tonnes?)\b|مش\b|كغ|كجم|طن)")
_BATCH_NUMBER = re.compile(r"(?:\b(?:batch|lot)\b|دفعه|تشغيله)[^\d|]*\d[\d/.:-]*")
# Within one name (they are joined by "|") no batch number ends after the last digit.
_UP_TO_LAST_NUMBER = re.compile(r"(.*\d[\d/.:-]*)(.*)", re.DOTALL)
_OTHER_FERTILIZER_NAME = re.compile(
    r"nitrate|phosph|sul(?:ph|f)|gypsum|potas|urea|\b(?:npk|tsp|ssp|dap|map)\b|\d-\d"
    r"|نترات|فوسف|كبريت|جبس|بوتاس|يوريا"
)


_ITS_SIZE = re.compile(r"\s*(?:mm|مم|ملم)\b")
_ITS_WEIGHT = re.compile(r"\s*(?:kg|كجم|كغم|كغ|كيلو\w*)\b")
_NAMES_NUTRIENTS = re.compile(r"\bn\W?p(?:\W?[ks])?\b|compound|مركب")


def _is_weight_range(name: str, found: re.Match[str]) -> bool:
    """True for two numbers followed by a weight unit, such as "50-100 kg"."""
    return bool(
        re.fullmatch(r"\d+(?:\.\d+)?-\d+(?:\.\d+)?", found[0])
        and _ITS_WEIGHT.match(name, found.end())
    )


def _product_grades(name: str) -> set[str]:
    """The distinct N-P-K style grades in a ``_plain_text`` name, e.g. ``{"0-46-0"}``.

    Dates, batch numbers, granule sizes and weight ranges ("50-100 kg/ha") are not grades.
    "18-46%" stays a grade: it is how nitrogen-phosphorus products are often written. So does
    "18-46 kg" when "NP", "N-P" or "compound" stands anywhere in the name.
    """
    name = _without_batch_numbers(name)
    name = re.sub(r"(\d) - (\d+(?:\.\d+)?) - (?=\d)", r"\1-\2-", name)
    nutrients = _NAMES_NUTRIENTS.search(name) is not None
    return {
        found[0].replace(":", "-")
        for found in _NUMBERS.finditer(name)
        if re.search("[-:]", found[0])
        and not _ITS_SIZE.match(name, found.end())
        and (nutrients or not _is_weight_range(name, found))
        and all((_as_float(part) or 0) <= 100 for part in re.split("[-:]", found[0]))
    }


def _without_batch_numbers(names: str) -> str:
    out = []
    for name in names.split("|"):
        found = _UP_TO_LAST_NUMBER.fullmatch(name)
        out.append(_BATCH_NUMBER.sub(" ", found[1]) + found[2] if found else name)
    return "|".join(out)


def _without_quantities(name: str) -> str:
    out, at = [], 0
    for found in _NUMBERS.finditer(name):
        unit = _ITS_UNIT.match(name, found.end()) if re.search("[-:]", found[0]) else None
        if unit:
            out += [name[at : found.start()], " "]
            at = unit.end()
    return "".join([*out, name[at:]])


def _has_npk_grade(name: str) -> bool:
    """True when the name states an N-P-K grade with some nutrient; no lime carries one."""
    for grade in _product_grades(_without_quantities(name)):
        parts = grade.split("-")
        npk = [_as_float(part) or 0 for part in parts[:3]]
        # "03-11-24" is a date: a grade has no zero before a digit.
        dated = any(re.match(r"0[1-9]", part) for part in parts)
        if len(parts) >= 3 and 0 < sum(npk) <= 100 and not dated:
            return True
    return False


_NAME_FIELDS = ("product_type", "product_ref", "product_name", "nutrient")
_MAX_NAME_CHARS = 500


def _is_no_name(value: Any) -> bool:
    """A list, an object or a text no product name needs: many patterns read these fields.

    An empty one says that there is no name, as a missing one does."""
    if isinstance(value, dict | list | tuple | set):
        return bool(value)
    return len(str(value)) > _MAX_NAME_CHARS


def _names_liming_material(*names: Any) -> bool:
    """True when a name holds a word for lime that nothing else in the name explains.

    A name is not proof of what the product is, so this only refuses a request that was not
    declared as lime. It never changes the product type, the rate or the lab support.
    """
    text = " | ".join(_plain_text(name) for name in names if name)
    text = re.sub(r"(?<=[^\W\d])-(?=[^\W\d])", " ", text.replace("_", " "))
    if _LIME_NAMED_FERTILIZER.search(_NITRATE_FREE.sub(" ", text)) or _has_npk_grade(text):
        return False
    text = _NOT_LIMING_PHRASE.sub(" ", text)
    # Fertilizer labels also state calcium as CaO, so CaO alone counts only without another
    # fertilizer's name.
    if re.search(r"\bcao\b", text) and not _OTHER_FERTILIZER_NAME.search(text):
        return True
    return _LIMING_NAME.search(text) is not None


def _normalize_product_type(value: Any) -> str:
    product = str(value or "fertilizer").strip().lower()
    return product if product in _ALLOWED_PRODUCTS else "fertilizer"


def _zones_from_params(params: dict[str, Any]) -> list[dict[str, Any]]:
    raw = params.get("zones") or params.get("productivity_zones")
    if isinstance(raw, list):
        return [z for z in raw if isinstance(z, dict)]
    return []


def _normalize_unit(value: Any) -> str | None:
    """Spelling-normalised unit (``"t/ha"`` -> ``"t_ha"``), or ``None`` when absent."""
    text = str(value or "").strip().lower().replace(" ", "").replace("/", "_")
    return text or None


def _zone_class(zone: dict[str, Any]) -> str | None:
    """The zone's stated productivity class, or ``None`` — never an invented one."""
    raw = str(zone.get("productivity_class") or zone.get("class") or "").strip().lower()
    return raw if raw in {"high", "medium", "low"} else None


def _text_id(value: Any) -> str:
    """A zone id as text (``1`` and ``"1"`` are the same id), or ``""`` when there is none."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, str | int):
        return ""
    return str(value).strip()


def _zone_id(zone: dict[str, Any], idx: int) -> str:
    return _text_id(zone.get("zone_id")) or f"zone-{idx + 1}"


def _zone_identity_problem(
    zones: list[dict[str, Any]], records: list[dict[str, Any]], product_type: str
) -> str | None:
    """Why lab results cannot be matched to these zones, or ``None``.

    A blank or repeated id, or an unnamed zone beside a result that names one, could attach
    a result to the wrong soil or hide one that forbids the dose.
    """
    if len(zones) > _MAX_ZONES:
        return "more_zones_than_supported"
    stated = [zone["zone_id"] for zone in zones if "zone_id" in zone]
    ids = [_zone_id(zone, idx) for idx, zone in enumerate(zones)]
    names_zones = any(
        _text_id(record.get("zone_id"))
        and str(record.get("analyte") or "").strip().lower() in _PRODUCT_LAB_EVIDENCE[product_type]
        for record in records
    )
    if (
        any(not _text_id(zid) for zid in stated)
        or len(set(ids)) != len(ids)
        or (names_zones and len(stated) != len(zones))
    ):
        return "ambiguous_zone_identity"
    return None


def _zone_area(zone: dict[str, Any]) -> float:
    area = _as_float(zone.get("area_ha"))
    if area is not None and area > 0:
        return area
    geom = zone.get("geometry")
    poly_area = polygon_area_ha(geom)
    if poly_area is not None:
        return poly_area
    bbox = bbox_from_polygon(geom) if isinstance(geom, dict) else None
    if bbox is None:
        bbox = normalize_bbox(zone.get("bbox"))
    return area_ha_for_bbox(bbox) if bbox else 0.0


def _zone_source_lineage(
    zone: dict[str, Any],
    evidence_context: dict[str, Any],
    lab_result_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Preserve evidence identity; never turn it into an execution authorization.

    ``lab_result_ids`` come only from the owner's lab block; a ``lab_result_ids`` key the
    model wrote into a zone's lineage is dropped, never repeated as lab provenance.
    """
    lineage = zone.get("source_lineage") if isinstance(zone.get("source_lineage"), dict) else {}
    out = dict(lineage)
    out.pop("lab_result_ids", None)
    if lab_result_ids:
        out["lab_result_ids"] = sorted(set(lab_result_ids))
    for key in (
        "management_zone_id",
        "yield_processing_digest",
        "canonical_yield_state_digest",
        "spectral_state_digest",
        "soil_profile_hash",
    ):
        value = zone.get(key)
        if value is None:
            value = evidence_context.get(key)
        if value is not None:
            out[key] = value
    evidence_ids = zone.get("evidence_ids") or evidence_context.get("evidence_ids") or []
    if isinstance(evidence_ids, list):
        out["evidence_ids"] = [str(v) for v in evidence_ids if str(v)]
    return out


def _base_rate(params: dict[str, Any]) -> float | None:
    """The requested base rate, or ``None``: the engine never supplies one of its own."""
    explicit = _as_float(params.get("base_rate"))
    return explicit if explicit is not None and explicit > 0 else None


def _base_rate_basis(
    base_rate: float, unit: str, fertilizer_basis: dict[str, Any] | None
) -> dict[str, Any]:
    """Where the base rate came from: always the request, never the laboratory value."""
    origin, source = "", "request_base_rate"
    if fertilizer_basis is not None and fertilizer_basis["input_basis"] == "nutrient":
        source = "request_nutrient_rate_and_grade"
        origin = (
            f" بتحويل {fertilizer_basis['nutrient_base_rate']:.10g} كغ "
            f"{fertilizer_basis['nutrient']}/هكتار بنسبة العنصر في المنتج "
            f"({fertilizer_basis['product_grade_pct']:.10g}٪)"
        )
    return {
        "source": source,
        "calculated_from_laboratory": False,
        "statement_ar": (
            f"المعدل الأساسي {base_rate:.10g} {_UNIT_AR[unit]} مأخوذ من الطلب{origin}. "
            "لم تحسبه نتيجة المختبر ولم تتحقق منه المنصة."
        ),
    }


# Names of fertilizers that carry phosphorus, and names that show another nutrient.
_PHOSPHORUS_NAME = re.compile(
    r"phosph(?!ogyps)|\bp2o5\b|\b(?:tsp|ssp|dap|map|npk|mkp)\b|\b(?:triple|single) super\b"
    r"|فو?سف(?!و?جبس)|\b(?:داب|ماب)\b|\b(?:تربل|تريبل) سوبر\b|\bسوبر (?:ثلاثي|احادي|تربل|تريبل)\b"
)
_PHOSPHORUS_FREE = re.compile(
    r"\bphosph\w+[ -]free\b|\b(?:free of|without|no) phosph\w+"
    r"|\b(?:خال(?:ي|يه)? من|بدون|بلا) (?:ال)?فو?سف\w*"
)
_OTHER_NUTRIENT_NAME = re.compile(
    r"\b(?:dap|map|mkp|urea|potash)\b|ammonium|nitrate|potassium"
    r"|\b(?:داب|ماب)\b|يوريا|امونيوم|نترات|بوتاس"
)


def _phosphorus_dose(params: dict[str, Any]) -> tuple[bool, str | None, str]:
    """``(adds phosphorus, why a deficit cannot support the dose, what to state in Arabic)``.

    Whether the product adds phosphorus decides if a sufficient soil speaks against it. A
    deficit supports it only when the declared nutrient is P2O5 and the named product states
    a phosphorus-only grade (``0-46-0``) equal to the declared percentage: it does not
    support more nitrogen, and a product name alone never identifies the grade.
    """
    nutrient_raw = str(params.get("nutrient") or "").strip()
    nutrient = _FERTILIZER_NUTRIENTS.get(nutrient_raw.lower())
    name = " | ".join(_plain_text(params.get(key)) for key in ("product_ref", "product_name"))
    grades = _product_grades(name)
    middle = {_as_float(grade.split("-")[1]) for grade in grades}
    adds_phosphorus = nutrient == "P2O5" or (
        any(part != 0 for part in middle)
        if grades
        else bool(_PHOSPHORUS_NAME.search(_PHOSPHORUS_FREE.sub(" ", name)))
    )
    if (nutrient_raw and nutrient != "P2O5") or not adds_phosphorus:
        return adds_phosphorus, "declared_nutrient_is_not_p2o5", ""
    grade = re.fullmatch(r"0+(?:\.0+)?-(\d+(?:\.\d+)?)-0+(?:\.0+)?", next(iter(grades), ""))
    if len(grades) > 1 or (grades and not grade) or _OTHER_NUTRIENT_NAME.search(name):
        return True, "product_is_not_phosphorus_only", ""
    percent = _as_float(params.get("product_grade_pct"))
    missing = []
    if not nutrient_raw:
        missing.append("العنصر المعلن للجرعة (P2O5)")
    if not name.strip(" |"):
        missing.append("اسم السماد مع تركيبته، مثل TSP 0-46-0")
    elif grade is None:
        missing.append("تركيبة السماد في اسمه، مثل 0-46-0")
    if percent is None:
        missing.append("نسبة P2O5 في السماد، مثل 46٪")
    if missing:
        return True, _DETAILS_MISSING, "اذكر: " + "، و".join(missing) + "."
    if grade is not None and float(grade[1]) != percent:
        return (
            True,
            _GRADE_MISMATCH,
            f"النسبة المعلنة {percent:.10g}٪ لا تطابق تركيبة السماد {grade[0]}؛ صحّح إحداهما.",
        )
    return True, None, ""


def _fertilizer_basis(params: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """The declared fertilizer rate basis, or ``(None, blocked_reason)``."""
    declared = str(params.get("rate_basis") or "").strip().lower() or None
    product_ref = str(params.get("product_ref") or params.get("product_name") or "").strip()
    grade = _as_float(params.get("product_grade_pct"))
    nutrient_raw = str(params.get("nutrient") or "").strip()
    nutrient_rate = _as_float(params.get("nutrient_rate"))
    base_rate = _as_float(params.get("base_rate"))
    if grade is not None and not 0 < grade <= 100:
        return None, "invalid_product_grade_pct"
    if declared == "product":
        if nutrient_rate is not None:
            return None, "conflicting_rate_basis"
        if base_rate is None or base_rate <= 0 or not product_ref:
            return None, "product_basis_incomplete"
        nutrient = _FERTILIZER_NUTRIENTS.get(nutrient_raw.lower()) if nutrient_raw else None
        if nutrient_raw and nutrient is None:
            return None, "unsupported_nutrient_basis"
        return {
            "input_basis": "product",
            "product_base_rate": base_rate,
            "product_ref": product_ref,
            "product_grade_pct": grade,
            "nutrient": nutrient,
            "nutrient_base_rate": None,
        }, None
    if declared not in {None, "nutrient"}:
        return None, "unsupported_rate_basis"
    if declared is None and not (nutrient_raw or nutrient_rate is not None):
        return None, "fertilizer_rate_basis_required"
    if base_rate is not None:
        # base_rate is a product rate; next to a nutrient rate it is ambiguous.
        return None, "conflicting_rate_basis"
    nutrient = _FERTILIZER_NUTRIENTS.get(nutrient_raw.lower())
    if nutrient is None:
        return None, "unsupported_nutrient_basis" if nutrient_raw else "nutrient_basis_incomplete"
    if nutrient_rate is None or nutrient_rate <= 0 or grade is None:
        return None, "nutrient_basis_incomplete"
    return {
        "input_basis": "nutrient",
        "product_base_rate": nutrient_rate / (grade / 100.0),
        "product_ref": product_ref or None,
        "product_grade_pct": grade,
        "nutrient": nutrient,
        "nutrient_base_rate": nutrient_rate,
    }, None


def _fertilizer_zone_fields(basis: dict[str, Any], factor: float, rate: float) -> dict[str, Any]:
    nutrient_rate = None
    if basis["nutrient_base_rate"] is not None:
        nutrient_rate = round(basis["nutrient_base_rate"] * factor, 2)
    elif basis["nutrient"] is not None and basis["product_grade_pct"] is not None:
        nutrient_rate = round(rate * basis["product_grade_pct"] / 100.0, 2)
    return {
        "rate_basis": "product",
        "product_ref": basis["product_ref"],
        "product_grade_pct": basis["product_grade_pct"],
        "nutrient": basis["nutrient"],
        "nutrient_rate_kg_ha": nutrient_rate,
    }


_FERTILIZER_BASIS_REQUIRED = [
    "nutrient (N|P2O5|K2O) + nutrient_rate (kg/ha) + product_grade_pct",
    "or rate_basis='product' + base_rate (kg product/ha) + product_ref",
]


def _is_analyte_record(record: Any) -> bool:
    """A lab record is one that carries a value for a known soil analyte.

    Accepted shapes: ``{"p": 12, "k": 20, ...}`` or ``{"analyte": "P", "value": 12}``.
    Strings, flags such as ``lab_results_available`` and records without an analyte value
    are not lab records. A stated value that is not a possible measurement is kept here so
    that ``_lab_ineligibility`` can refuse it by name.
    """
    if not isinstance(record, dict):
        return False
    if str(record.get("analyte") or "").strip().lower() in _LAB_ANALYTES:
        if record.get("value") is not None:
            return True
    return any(
        str(key).strip().lower() in _LAB_ANALYTES and _as_float(value) is not None
        for key, value in record.items()
    )


def _owner_lab_block(evidence_context: dict[str, Any], field_id: str | None) -> dict[str, Any]:
    """The owner's lab block when it is for this field and tenant, else ``{}``."""
    block = evidence_context.get(_OWNER_LAB_BLOCK)
    if not isinstance(block, dict) or block.get("owner") != _LAB_RESULT_OWNER:
        return {}
    block_field = block.get("field_id")
    if block_field is not None and (field_id is None or str(block_field) != str(field_id)):
        return {}
    block_tenant = block.get("tenant_id")
    context_tenant = evidence_context.get("tenant_id")
    if block_tenant is not None and (
        context_tenant is None or str(block_tenant) != str(context_tenant)
    ):
        return {}
    return block


def _owner_lab_gap(block: dict[str, Any]) -> str | None:
    """Why the block may not hold every approved result of the field, or ``None``."""
    if block.get("results_omitted_by_budget") or block.get("reason") == "too_many_soil_lab_results":
        return _RESULTS_INCOMPLETE
    if block.get("reason") == "approved_soil_lab_read_failed":
        return _RESULTS_UNREADABLE
    return None


def _owner_lab_records(
    evidence_context: dict[str, Any], field_id: str | None
) -> list[dict[str, Any]]:
    """Approved lab records the lab owner issued, read only from ``evidence_context``.

    W0-12: lab support is never taken from tool parameters. The model writes the
    parameters, so ``params["lab_results"]`` (or ``soil_lab_results``) is ignored. The
    only accepted source is the server-built context block
    ``evidence_context["approved_soil_lab"]``::

        {"owner": "sahool-platform", "field_id": "<field>",
         "results": [{"result_id": "...", "analyte": "p", "value": 12,
                      "quality_status": "approved", "zone_id": "<optional>"}]}

    ``owner`` must name the writer of ``soil_lab_results`` (docs/architecture/
    db_ownership.yml). A record counts only with a non-empty ``result_id``,
    ``quality_status == "approved"`` and a value for a known analyte. A
    block for another field is ignored, and so is a block naming a tenant other than the
    context's ``tenant_id``. Anything else is no lab evidence (fail closed).
    """
    block = _owner_lab_block(evidence_context, field_id)
    results = block.get("results")
    if not isinstance(results, list):
        return []
    accepted: list[dict[str, Any]] = []
    for record in results:
        if not isinstance(record, dict):
            continue
        result_id = record.get("result_id")
        if not isinstance(result_id, str) or not result_id.strip():
            continue
        if record.get("quality_status") != "approved":
            continue
        if not _is_analyte_record(record):
            continue
        accepted.append(record)
    return accepted


def _depth_declared(record: dict[str, Any]) -> bool:
    top, bottom = _as_float(record.get("depth_cm_from")), _as_float(record.get("depth_cm_to"))
    return top is not None and bottom is not None and 0 <= top < bottom


def _lab_value(record: dict[str, Any], analyte: str) -> float | None:
    """The measured value, or ``None`` when no such measurement is physically possible."""
    value = _as_float(record.get("value"))
    if value is None:
        return None
    if analyte == "phosphorus_mg_kg":
        return value if value >= 0 else None
    if analyte == "ph":
        return value if 0 < value <= 14 else None
    low, high = _PERCENT_RANGE
    return value if low <= value <= high else None


def _lab_ineligibility(
    record: dict[str, Any], product_type: str, phosphorus: tuple[bool, str | None, str], as_of
) -> str | None:
    """``None`` when ``record`` is lab evidence for ``product_type``; else why it is not.

    F-SN-01: the analyte must be relevant to the product, in its canonical unit, by a
    calibrated method where one is required, from a sample with a declared depth interval
    that is current under the shared policy (``shared.soil_sampling_guidance``).

    The value must also be possible and must point towards the dose. Phosphorus supports
    only a phosphorus dose, and only below the platform's Olsen-P threshold. The value is
    compared before the product details in ``phosphorus`` (see ``_phosphorus_dose``), so a
    sufficient soil is reported as such for any product that adds phosphorus. A zone id that is present but blank does not make a
    result field-wide. A pH of 7 or
    more is reported as such whatever its age, unit or depth, because it forbids lime. Below
    7 this engine sets no threshold: at which acid pH to lime is an agronomist's decision.
    """
    analyte = str(record.get("analyte") or "").strip().lower()
    policy = _PRODUCT_LAB_EVIDENCE.get(product_type, {}).get(analyte)
    if policy is None:
        return _NOT_RELEVANT
    value = _lab_value(record, analyte)
    if value is None:
        return _IMPOSSIBLE
    if analyte == "ph" and value >= _NEUTRAL_PH:
        return _PH_NOT_ACID
    adds_phosphorus, phosphorus_problem, _ = phosphorus
    if analyte == "phosphorus_mg_kg" and not adds_phosphorus:
        return phosphorus_problem
    unit, methods = policy
    if str(record.get("unit") or "").strip() != unit:
        return "unit_not_comparable"
    if methods is not None and str(record.get("method_code") or "").strip().lower() not in methods:
        return "method_not_calibrated"
    if not _depth_declared(record):
        return "sample_depth_unknown"
    limitation = sample_currency_limitation(record.get("sampled_on"), as_of)
    if limitation is not None:
        return limitation
    if analyte == "phosphorus_mg_kg" and value >= OLSEN_P_DEFICIENT_BELOW_MG_KG:
        return _P_NOT_DEFICIENT
    if analyte == "phosphorus_mg_kg" and phosphorus_problem is not None:
        return phosphorus_problem
    if not _text_id(record.get("zone_id", "field")):
        return "invalid_lab_zone"
    return None


def _lab_zone_ids(
    records: list[dict[str, Any]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Return ({zone_id: result ids}, field-level composite result ids).

    A record with a ``zone_id`` supports only that zone; a record without one is a
    field-level composite and supports every zone.
    """
    zone_ids: dict[str, list[str]] = {}
    field_level: list[str] = []
    for record in records:
        result_id = str(record["result_id"]).strip()
        zid = _text_id(record.get("zone_id"))
        if zid:
            zone_ids.setdefault(zid, []).append(result_id)
        else:
            field_level.append(result_id)
    return zone_ids, field_level


def _zone_lab_evidence(
    records: list[dict[str, Any]],
    zone_ids: list[str],
    product_type: str,
    phosphorus: tuple[bool, str | None, str],
    incomplete: bool,
) -> tuple[list[list[str]], list[set[str]], list[tuple[dict[str, Any], str]]]:
    """Per zone: the supporting result ids and the reasons a result speaks against the dose.

    Conflicting results in one zone (a composite and a zone sample, or two depths): the one
    against the dose wins and the zone has no lab support. The overruled result is listed
    as not eligible with that reason. ``incomplete`` means the context budget dropped some
    results: one of them could forbid the dose, so none of the rest supports it. The third
    value lists every result not used and why.
    """
    as_of = datetime.now(UTC).date()
    eligible: list[dict[str, Any]] = []
    ineligible: list[tuple[dict[str, Any], str]] = []
    field_against: set[str] = set()
    against_by_zone: dict[str, set[str]] = {}
    for record in records:
        reason = _lab_ineligibility(record, product_type, phosphorus, as_of)
        if reason is None and incomplete:
            reason = _RESULTS_INCOMPLETE
        if reason is None:
            eligible.append(record)
            continue
        ineligible.append((record, reason))
        if reason in _AGAINST_DOSE:
            zid = _text_id(record.get("zone_id"))
            (against_by_zone.setdefault(zid, set()) if zid else field_against).add(reason)
    by_zone, field_level = _lab_zone_ids(eligible)
    against = [field_against | against_by_zone.get(zid, set()) for zid in zone_ids]
    support = [
        [] if vetoed else field_level + by_zone.get(zid, [])
        for zid, vetoed in zip(zone_ids, against, strict=True)
    ]
    used = {rid for ids in support for rid in ids}
    for record in eligible:
        zid = _text_id(record.get("zone_id"))
        if str(record["result_id"]).strip() not in used and (not zid or zid in zone_ids):
            ineligible.append((record, _OVERRULED))
    return support, against, ineligible


def _results_against_ar(
    records: list[dict[str, Any]], ineligible: list[tuple[dict[str, Any], str]], against: str
) -> str:
    """The results that speak against the dose, and how an outdated one is replaced."""
    blocking = [record for record, reason in ineligible if reason == against]
    others = [record for record in records if record not in blocking]
    label = "Olsen-P" if against == _P_NOT_DEFICIENT else "pH"
    described, repeat, undeclared = [], False, False
    for record in blocking:
        method = str(record.get("method_code") or "").strip()
        sampled_on = str(record.get("sampled_on") or "")
        zone = _text_id(record.get("zone_id"))
        depth = (
            f"{_as_float(record['depth_cm_from']):.10g}–{_as_float(record['depth_cm_to']):.10g} سم"
            if _depth_declared(record)
            else "غير معلن"
        )
        described.append(
            f"{label} = {_as_float(record['value']):.10g} (تاريخ العينة {sampled_on or 'غير معروف'}، "
            f"الطريقة {method or 'غير معلنة'}، العمق {depth}{f'، المنطقة {zone}' if zone else ''})"
        )
        # Older than another result of the same analyte that covers the same soil.
        outdated = any(
            str(other.get("analyte")).lower() == str(record.get("analyte")).lower()
            and str(other.get("sampled_on") or "") > sampled_on
            and (not zone or _text_id(other.get("zone_id")) in {"", zone})
            for other in others
        ) or bool(sample_currency_limitation(record.get("sampled_on"), datetime.now(UTC).date()))
        complete = bool(method and sampled_on and _depth_declared(record))
        repeat = repeat or (outdated and complete)
        undeclared = undeclared or (outdated and not complete)
    text = "النتيجة المانعة: " + "؛ ".join(described[:_RESULTS_DESCRIBED])
    if len(described) > _RESULTS_DESCRIBED:
        text += f"؛ و{len(described) - _RESULTS_DESCRIBED} غيرها"
    text += "."
    if repeat:
        text += (
            " نتيجة أحدث بطريقة أو عمق مختلف لا تلغي نتيجة أقدم؛ أعد القياس نفسه بالطريقة "
            "والعمق نفسيهما لتحل نتيجته محلها."
        )
    if undeclared:
        text += (
            " والنتيجة التي لم تُعلن طريقتها أو تاريخها أو عمقها لا تلغيها نتيجة أحدث: يستكمل "
            "المختبر بياناتها أو يلغيها، وقبول الأحدث بدلاً منها قرار مهندس زراعي."
        )
    return text


def _causes_ar(ineligible: list[tuple[dict[str, Any], str]], product_details_ar: str) -> str:
    """The actual reasons the approved results did not support the dose, each once."""
    reasons = dict.fromkeys(reason for _, reason in ineligible if reason != _NOT_RELEVANT)
    causes = [_REASON_AR[reason] for reason in reasons]
    text = "السبب: " + "؛ ".join(causes) + "." if causes else ""
    if product_details_ar and {_DETAILS_MISSING, _GRADE_MISMATCH} & set(reasons):
        text += " " + product_details_ar
    return text


_LAB_BASIS_FIELDS = (
    "result_id",
    "analyte",
    "value",
    "unit",
    "method_code",
    "sample_id",
    "sampled_on",
    "approved_at",
    "approval_ref",
    "zone_id",
    "depth_cm_from",
    "depth_cm_to",
)


def _basis_record(record: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
    """The record as reported. One about another analyte is shortened: a full lab panel of
    those would push the whole result over the tool-result budget and hide the card."""
    fields = _LAB_BASIS_FIELDS
    if reason == _NOT_RELEVANT:
        fields = ("result_id", "analyte", "value", "unit", "method_code", "zone_id")
    out = {key: record.get(key) for key in fields if record.get(key) is not None}
    if reason is not None:
        out["reason"] = reason
    value = out.get("value")
    if isinstance(value, float) and not math.isfinite(value):
        out["value"] = str(value)  # JSON has no NaN or infinity
    return out


def _laboratory_basis(
    records: list[dict[str, Any]],
    used_ids: set[str],
    ineligible: list[tuple[dict[str, Any], str]] | None = None,
    phosphorus_sufficient: bool = False,
) -> dict[str, Any]:
    """The approved lab results the prescription used, as the owner issued them.

    Each used record keeps its method, unit, sampling date, depth and approval reference.
    No used record ⇒ the prescription says it was computed without laboratory data.
    Approved results that were not evidence for this product are listed in
    ``not_eligible`` with their reason (F-SN-01), never silently dropped. Results about other
    analytes are only counted when there are more than one sample holds: a panel per zone
    would hide the card.
    """
    used = [
        _basis_record(record) for record in records if str(record["result_id"]).strip() in used_ids
    ]
    other = sum(reason == _NOT_RELEVANT for _, reason in ineligible or [])
    list_other = other <= _OTHER_ANALYTES_LISTED
    not_eligible = [
        _basis_record(record, reason)
        for record, reason in ineligible or []
        if list_other or reason != _NOT_RELEVANT
    ]
    unlisted = {} if list_other else {"other_analytes_not_listed": other}
    if used:
        return {
            "status": "approved_laboratory_results",
            "owner": _LAB_RESULT_OWNER,
            "results": used,
            "not_eligible": not_eligible,
            **unlisted,
        }
    statement = "حُسبت هذه الوصفة دون بيانات مختبر تربة معتمدة لهذا الحقل."
    if phosphorus_sufficient:
        statement = (
            "نتيجة المختبر المعتمدة تبيّن أن الفوسفور غير ناقص؛ الجرعة تقديرية لا يدعمها التحليل."
        )
    elif not_eligible:
        statement = (
            "حُسبت هذه الوصفة دون دعم من المختبر: للحقل نتائج معتمدة لا تدعم هذه الجرعة، "
            "والسبب مذكور مع كل نتيجة."
        )
    return {
        "status": "computed_without_laboratory_data",
        "statement_ar": statement,
        "results": [],
        "not_eligible": not_eligible,
        **unlisted,
    }


def _confidence(completeness_score: float, lab_supported: bool) -> float:
    """Module confidence rule: lab-supported output vs estimated output."""
    confidence = 0.62 + (0.18 if lab_supported else 0.0)
    confidence += min(max(completeness_score, 0), 1) * 0.12
    if not lab_supported:
        confidence -= 0.12
    return round(max(0.38, min(confidence, 0.88)), 2)


def _blocked(
    field_id: str | None,
    completeness: dict[str, Any],
    reason: str,
    required: list[str],
    detail_ar: str = "",
    **gate_extra: Any,
) -> dict[str, Any]:
    """A blocked answer. ``detail_ar`` completes the fixed message with this field's facts."""
    message = " ".join(filter(None, (_BLOCK_MESSAGE_AR.get(reason), detail_ar)))
    if message:
        gate_extra["message_ar"] = message
    return {
        "field_id": field_id,
        "vra_prescription": None,
        "prescription_zones": [],
        "requires_user_confirmation": True,
        "ready_for_machine_export": False,
        "readiness_gate": {
            "status": "blocked",
            "reason": reason,
            "required_before_vra": required,
            **gate_extra,
        },
        "data_completeness": completeness,
        "method": "vra_prescription_readiness_gate",
    }


def _data_completeness(
    params: dict[str, Any], zones: list[dict[str, Any]], has_lab: bool
) -> dict[str, Any]:
    has_sampling_plan = isinstance(
        params.get("soil_sampling_plan") or params.get("sampling_plan"), dict
    )
    has_crop = bool(str(params.get("crop") or params.get("crop_hint") or "").strip())
    return {
        "zones": bool(zones),
        "soil_sampling_plan": has_sampling_plan,
        "lab_results": has_lab,
        "crop_target": has_crop,
        "score": round(
            (0.35 if zones else 0.0)
            + (0.2 if has_sampling_plan else 0.0)
            + (0.3 if has_lab else 0.0)
            + (0.15 if has_crop else 0.0),
            2,
        ),
    }


def generate_vra_prescription(
    params: dict[str, Any],
    *,
    field_id: str | None = None,
    evidence_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a confirmable VRA prescription proposal.

    Readiness gate:
    - zones are required;
    - lab data is preferred;
    - estimated prescriptions require ``allow_estimated=true`` and are clearly marked;
    - that consent is needed as soon as one zone has no supporting result, including when
      its analysis shows that phosphorus is not deficient;
    - every product needs an explicit base rate; the engine has no default;
    - lime needs an eligible acid pH result for every zone, whatever the consent.

    A fertilizer rate is raised above the base rate only in a low zone whose phosphorus is
    shown deficient. The lime rate is never adjusted: a productivity class says nothing
    about the lime a soil needs. Only an explicit ``product_type="lime"`` is lime: another
    product whose name or type holds a word for lime is refused, with or without consent.
    """
    params = params if isinstance(params, dict) else {}
    zones = _zones_from_params(params)
    product_type = _normalize_product_type(params.get("product_type"))
    if any(_is_no_name(params.get(key)) for key in _NAME_FIELDS):
        return _blocked(
            field_id,
            _data_completeness(params, zones, False),
            "product_name_is_not_a_short_text",
            [f"one product name of at most {_MAX_NAME_CHARS} characters"],
        )
    if product_type != "lime" and _names_liming_material(
        *(params.get(key) for key in _NAME_FIELDS)
    ):
        return _blocked(
            field_id,
            _data_completeness(params, zones, False),
            "lime_must_be_requested_as_lime",
            ["product_type='lime' with base_rate in t_ha", "or a product name without a lime word"],
        )
    allow_estimated = params.get("allow_estimated") is True
    used_zones = zones[:_MAX_ZONES]
    ctx = evidence_context if isinstance(evidence_context, dict) else {}
    owner_lab = _owner_lab_records(ctx, field_id)
    lab_gap = _owner_lab_gap(_owner_lab_block(ctx, field_id))
    phosphorus = _phosphorus_dose(params)
    zone_ids = [_zone_id(zone, idx) for idx, zone in enumerate(used_zones)]
    zone_lab_ids, zone_against, ineligible_lab = _zone_lab_evidence(
        owner_lab,
        zone_ids,
        product_type,
        phosphorus,
        incomplete=lab_gap is not None,
    )
    other = sum(reason == _NOT_RELEVANT for _, reason in ineligible_lab)
    list_other = other <= _OTHER_ANALYTES_LISTED
    # A block counts the same rows as the card does, so its reason fits the result budget.
    lab_not_used: dict[str, Any] = {
        "lab_results_not_eligible": {
            str(record["result_id"]): reason
            for record, reason in ineligible_lab
            if list_other or reason != _NOT_RELEVANT
        },
        **({} if list_other else {"other_analytes_not_listed": other}),
    }
    zone_has_lab = [bool(ids) for ids in zone_lab_ids]
    has_lab = any(zone_has_lab)
    model_lab_ignored = any(params.get(key) for key in _MODEL_LAB_PARAMS)
    completeness = _data_completeness(params, zones, has_lab)

    if not zones:
        return _blocked(
            field_id, completeness, "missing_productivity_zones", ["approved_productivity_zones"]
        )

    if product_type in {"fertilizer", "lime"}:
        problem = _zone_identity_problem(zones, owner_lab, product_type)
        if problem is not None:
            return _blocked(
                field_id, completeness, problem, [f"distinct_zone_ids (at most {_MAX_ZONES})"]
            )

    unit = _DEFAULT_UNITS[product_type]
    requested_unit = _normalize_unit(params.get("unit"))
    if requested_unit is not None and requested_unit != unit:
        return _blocked(
            field_id,
            completeness,
            "unit_mismatch_for_product",
            ["unit_matching_product_type"],
            f"الوحدة المطلوبة: {_UNIT_AR[unit]}.",
            requested_unit=requested_unit,
            expected_unit=unit,
        )

    zone_classes = [_zone_class(zone) for zone in used_zones]
    unclassified = [
        _zone_id(zone, idx) for idx, zone in enumerate(used_zones) if zone_classes[idx] is None
    ]
    if unclassified:
        return _blocked(
            field_id,
            completeness,
            "unclassified_productivity_zones",
            ["productivity_class_per_zone"],
            unclassified_zone_ids=unclassified,
        )

    unsupported = [zid for zid, lab in zip(zone_ids, zone_has_lab, strict=True) if not lab]
    not_deficient = [
        zid
        for zid, reasons in zip(zone_ids, zone_against, strict=True)
        if _P_NOT_DEFICIENT in reasons
    ]
    # What the person is told is about the requested zones, not about the rest of the field.
    told = [
        (record, why)
        for record, why in ineligible_lab
        if _text_id(record.get("zone_id")) in {"", *zone_ids}
    ]
    causes_ar = _causes_ar(told, phosphorus[2])
    if product_type == "lime" and unsupported:
        not_acid = any(_PH_NOT_ACID in reasons for reasons in zone_against)
        reason = "soil_ph_not_acid" if not_acid else lab_gap or "missing_acid_soil_ph_result"
        detail = _results_against_ar(owner_lab, told, _PH_NOT_ACID) if not_acid else causes_ar
        return _blocked(
            field_id,
            completeness,
            reason,
            ["approved_soil_ph_result_below_7_per_zone"],
            f"{detail} المناطق: {', '.join(unsupported)}.".strip(),
            zones_without_acid_ph=unsupported,
            **lab_not_used,
        )
    if unsupported and not allow_estimated:
        if not_deficient:
            reason = "phosphorus_analysis_shows_no_deficiency"
            detail = _results_against_ar(owner_lab, told, _P_NOT_DEFICIENT)
        else:
            lacking = {_DETAILS_MISSING, _GRADE_MISMATCH} & {why for _, why in told}
            reason = lab_gap or (
                "phosphorus_product_details_required"
                if lacking
                else "missing_lab_results_or_estimation_consent"
            )
            detail = "" if lab_gap else causes_ar
        return _blocked(
            field_id,
            completeness,
            reason,
            ["soil_lab_results", "or_explicit_allow_estimated"],
            f"{detail} المناطق: {', '.join(unsupported)}.".strip(),
            zones_without_lab_support=unsupported,
            model_lab_results_ignored=model_lab_ignored,
            **lab_not_used,
        )

    fertilizer_basis: dict[str, Any] | None = None
    if product_type == "fertilizer":
        fertilizer_basis, basis_problem = _fertilizer_basis(params)
        if fertilizer_basis is None:
            return _blocked(
                field_id,
                completeness,
                basis_problem or "fertilizer_rate_basis_required",
                list(_FERTILIZER_BASIS_REQUIRED),
            )
        base_rate = round(fertilizer_basis["product_base_rate"], 2)
    else:
        requested = _base_rate(params)
        if requested is None:
            return _blocked(
                field_id, completeness, "base_rate_required", [f"explicit base_rate ({unit})"]
            )
        base_rate = requested
    limit = _MAX_BASE_RATE_INPUT[product_type]
    if not 0 < round(base_rate, 2) <= limit:
        return _blocked(
            field_id,
            completeness,
            "base_rate_outside_input_check",
            [f"base_rate from 0.01 to {limit:.10g} {unit}"],
            f"المعدل المطلوب خارج فحص الإدخال (من 0.01 إلى {limit:.10g} {_UNIT_AR[unit]}). هذا الحد "
            "يكشف خطأ الكتابة أو الوحدة فقط، وليس توصية زراعية."
            + (
                " معدل البذار هنا بذور لكل متر مربع، لا لكل هكتار."
                if product_type == "seed"
                else ""
            ),
        )
    crop = str(params.get("crop") or params.get("crop_hint") or "unspecified")
    target_yield = _as_float(params.get("target_yield"))
    lab_confidence = _confidence(completeness["score"], True)
    estimated_confidence = _confidence(_data_completeness(params, zones, False)["score"], False)

    classes = [c for c in zone_classes if c is not None]  # all classified past the gate
    prescription_zones: list[dict[str, Any]] = []
    total_area = 0.0
    weighted_total = 0.0
    weighted_confidence = 0.0
    for idx, zone in enumerate(used_zones):
        zclass = classes[idx]
        zone_lab = zone_has_lab[idx]
        zone_confidence = lab_confidence if zone_lab else estimated_confidence
        area = round(_zone_area(zone), 3)
        factor = _CLASS_RATE_FACTOR[zclass]
        rationale = _CLASS_RATIONALE_AR[zclass]
        if product_type == "lime":
            factor, rationale = 1.0, _LIME_RATIONALE_AR
        elif product_type == "fertilizer" and zclass == "low":
            factor = factor if zone_lab else 1.0
            rationale = _LOW_ZONE_RATIONALE_AR[zone_lab]
        elif zclass == "low":
            # A texture result supports the plan but says nothing about giving more.
            factor = min(factor, 1.08)
        rate = round(base_rate * factor, 2)
        total_area += max(area, 0.0)
        weighted_total += max(area, 0.0) * rate
        weighted_confidence += max(area, 0.0) * zone_confidence
        prescription_zones.append(
            {
                "zone_id": _zone_id(zone, idx),
                "productivity_class": zclass,
                "area_ha": area,
                "rate": rate,
                "unit": unit,
                "product_type": product_type,
                "geometry": zone.get("geometry"),
                "confidence": zone_confidence,
                "rationale_ar": rationale,
                "evidence_level": "lab_supported"
                if zone_lab
                else "estimated_requires_agronomist_review",
                "source_lineage": _zone_source_lineage(zone, ctx),
            }
        )
        if fertilizer_basis is not None:
            prescription_zones[-1].update(_fertilizer_zone_fields(fertilizer_basis, factor, rate))
        if zone_lab_ids[idx]:
            prescription_zones[-1]["source_lineage"]["lab_result_ids"] = sorted(
                set(zone_lab_ids[idx])
            )

    all_lab = all(zone_has_lab)
    avg_rate = round(weighted_total / total_area, 2) if total_area > 0 else base_rate
    # Prescription confidence is the area-weighted mean of the zone confidences, so a
    # lab record for one zone does not lift the whole map to lab-supported confidence.
    if total_area > 0:
        confidence = round(weighted_confidence / total_area, 2)
    else:
        confidence = round(
            sum(z["confidence"] for z in prescription_zones) / len(prescription_zones), 2
        )
    laboratory_basis = _laboratory_basis(
        owner_lab,
        {rid for ids in zone_lab_ids for rid in ids},
        ineligible_lab,
        phosphorus_sufficient=bool(not_deficient),
    )
    # V62.2 — gate: zones derived from geometry only (no NDVI/index evidence) are too weak
    # to anchor a VRA prescription; flag and require stronger zoning before execution.
    _GEOM_SEEDED = {"geometry_seeded_zoning_fallback", "geometry_seeded_sampling_fallback"}
    zoning_evidence_backed = any(
        str(z.get("zoning_method") or "").strip() not in _GEOM_SEEDED for z in zones
    )
    readiness_status = "proposal_only" if not has_lab else "review_required_before_export"
    warnings: list[str] = []
    if not_deficient:
        warnings.append(
            f"التحليل المعتمد يبيّن أن الفوسفور غير ناقص (حدّ النقص في المنصة أقل من "
            f"{OLSEN_P_DEFICIENT_BELOW_MG_KG:g} ملغ/كغ) في المناطق ({', '.join(not_deficient)})؛ لا يدعم "
            f"هذه الجرعة. {_results_against_ar(owner_lab, told, _P_NOT_DEFICIENT)} المعروض "
            "تقدير طُلب صراحةً، ولا يُعتمد ولا يُصدّر للآلة إلا إن أقرّه مهندس زراعي جرعة صيانة."
        )
    if product_type == "lime":
        warnings.append(
            "نتيجة pH دون 7 تعني تربة حامضية فقط؛ الحاجة إلى الجير وحدّها وكميتها قرار مهندس زراعي."
        )
    if not zoning_evidence_backed:
        warnings.append(
            "المناطق مشتقّة من الهندسة فقط (بلا NDVI/مؤشّرات)؛ الوصفة ضعيفة زراعياً — "
            "زوّد شبكة NDVI أو مناطق مؤكّدة قبل أي اعتماد أو تصدير."
        )
    missing = ", ".join(zid for zid in unsupported if zid not in not_deficient)
    if lab_gap:
        warnings.append(f"الوصفة تقديرية. {_BLOCK_MESSAGE_AR[lab_gap]}")
    elif not has_lab and not not_deficient and not causes_ar:
        warnings.append(
            "الوصفة تقديرية: لا نتيجة مختبر معتمدة تخص هذا المنتج في الحقل؛ لا تُصدّر للآلة قبل "
            "مراجعة مهندس زراعي أو نتائج تربة."
        )
    elif missing:
        warnings.append(
            f"لا نتيجة مختبر تدعم الجرعة في المناطق ({missing})؛ معدّلاتها تقديرية وتحتاج مراجعة "
            "مهندس زراعي."
        )
    if {why for _, why in told} - {_P_NOT_DEFICIENT, _NOT_RELEVANT}:
        warnings.append(f"نتائج مختبر معتمدة لم تدعم هذه الجرعة. {causes_ar}")
    if model_lab_ignored:
        warnings.append(
            "نتائج المختبر المرسلة في معاملات الأداة لا تُعتمد دليلاً؛ دعم المختبر يُقرأ فقط من "
            "النتائج المعتمدة الصادرة عن مالك بيانات المختبر."
        )
    if crop == "unspecified":
        warnings.append(
            "المحصول غير محدد؛ استخدم هدفاً عاماً ولا تعتمد الوصفة للتنفيذ قبل تحديد المحصول والمرحلة."
        )

    # V62.3 — raster-quality machine-readiness gate. When an NDVI-grid evidence object is
    # supplied (v62.3 contract), evaluate valid-pixel/coverage/cloud/staleness and surface a
    # structured verdict. Fail-closed: missing/low quality ⇒ machine_ready=False. This never
    # relaxes the existing (always-False) export gate — it only makes the raster-quality
    # dimension explicit and adds an Arabic warning when the imagery is too weak/stale.
    ndvi_evidence = ctx.get("ndvi_grid_evidence")
    raster_quality: dict[str, Any] | None = None
    if isinstance(ndvi_evidence, dict):
        zm = (
            "ndvi_kmeans_clustering"
            if zoning_evidence_backed
            else "geometry_seeded_zoning_fallback"
        )
        raster_quality = evaluate_machine_readiness(ndvi_evidence, zoning_method=zm)
        if not raster_quality["machine_ready"]:
            warnings.append(
                "جودة الصور دون عتبة التنفيذ الآليّ (بكسلات صالحة/تغطية غير كافية أو مناطق "
                "هندسية فقط)؛ لا تُصدَّر الوصفة للآلة قبل مشهد أعلى جودة."
            )
        elif "stale_scene" in raster_quality["warnings"]:
            warnings.append(
                "المشهد المستخدم قديم (تجاوز عتبة الحداثة)؛ راجع صورة أحدث قبل اعتماد الوصفة."
            )

    basis_meta: dict[str, Any] = {}
    if fertilizer_basis is not None:
        basis_meta = {
            "rate_basis": "product",
            "input_basis": fertilizer_basis["input_basis"],
            "product_ref": fertilizer_basis["product_ref"],
            "product_grade_pct": fertilizer_basis["product_grade_pct"],
            "nutrient": fertilizer_basis["nutrient"],
            "nutrient_base_rate_kg_ha": fertilizer_basis["nutrient_base_rate"],
        }
    return {
        "field_id": field_id,
        "method": "map_based_vra_zone_prescription_v62",
        "vra_prescription": {
            "prescription_id": "vra-proposal-1",
            "product_type": product_type,
            "crop": crop,
            "target_yield": target_yield,
            "base_rate": base_rate,
            "base_rate_basis": _base_rate_basis(base_rate, unit, fertilizer_basis),
            "average_rate": avg_rate,
            "unit": unit,
            "total_area_ha": round(total_area, 3),
            "confidence": confidence,
            "readiness_status": readiness_status,
            "machine_export_formats": _available_export_formats(),
            "requires_agronomist_review": True,
            "source_lineage": _zone_source_lineage(
                {}, ctx, [rid for ids in zone_lab_ids for rid in ids]
            ),
            "laboratory_basis": laboratory_basis,
            **basis_meta,
        },
        "prescription_zones": prescription_zones,
        "data_completeness": completeness,
        "readiness_gate": {
            "status": readiness_status,
            "reason": "lab_supported"
            if all_lab
            else ("partial_lab_support" if has_lab else "estimated_on_explicit_request"),
            "zoning_evidence_backed": zoning_evidence_backed,
            "lab_evidence_source": _OWNER_LAB_BLOCK if has_lab else None,
            "laboratory_basis": laboratory_basis["status"],
            "model_lab_results_ignored": model_lab_ignored,
            "ready_for_machine_export": False,
            "raster_quality": raster_quality,  # v62.3 verdict (None if no NDVI evidence)
            "required_before_export": [
                "human_approval",
                "agronomist_review",
                "equipment_adapter_selection",
            ],
        },
        "warnings": warnings,
        "requires_user_confirmation": True,
        "ready_for_machine_export": False,
        "persistence": "proposal_only_until_user_confirms",
        "next_step": "approve_create_prescription_map_or_refine_with_lab_results",
    }
