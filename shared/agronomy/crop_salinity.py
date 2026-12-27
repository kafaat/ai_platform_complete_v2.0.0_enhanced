"""عقد معنى قيم الملوحة/الملاءمة للمحاصيل — يسمّي ما يقيسه كلّ رقم قبل مقارنته.

لماذا (CROP-SUITABILITY-IMPLEMENTATIONS-DIVERGE-01): في المستودع ثلاثة أرقام لملوحة الذرة
الرفيعة لا تقيس الشيء نفسه:

  • ``soil-service/soil_science.py`` ``ec_max = 8.0`` — الدرجة تبقى 1 حتى نصفه ثمّ تهبط خطّيّاً
    إلى **صفر عنده** (حدّ الدرجة الصفريّة)، والتجميع أدنى العوامل.
  • ``sahool-platform/api/crop_suitability.py`` ``ec_max_dsm = 6.5`` — الشكل نفسه (صفر عند
    الحدّ)، لكنّ التجميع مجموع مرجّح بـ``_WEIGHTS`` مع سقف 0.35 عند الفشل الحاسم.
  • بطاقة المحصول ``core/crop_cards/sorghum.yaml`` ``threshold_ece_ds_m = 6.8`` و
    ``slope_pct_per_ds_m = 16.0`` (FAO-56 الجدول 23 / Maas–Hoffman 1977) — 6.8 هي ECe التي
    **يبدأ** عندها انخفاض الغلّة، و16 ميل الانخفاض (٪ لكلّ dS/m). إرشاد منشور لا معايرة مزرعة.

نسخ 6.8 إلى صيغة «صفر عند الحدّ» يخلط «بداية تراجع الغلّة» بـ«الدرجة تبلغ الصفر». لذا لا يختار
هذا العقد رقماً؛ بل يسمّي لكلّ قيمة **معناها** (``ValueMeaning``) و**الكمّيّة المقيسة**
(``Quantity``: ECe للتربة ≠ ECw لماء الريّ — لا تُخلَطان أبداً) و**طريقة القياس** و**المرجع
وإصداره**، ويُعلن السياسات المسمّاة (``SuitabilityPolicy``). كلّ خدمة تُعلن سياستها الحاليّة
صراحةً وتُبقي سلوكها وشكل ردّها كما هما؛ سياسة Maas–Hoffman مرجعيّة موثّقة **غير تشغيليّة**
— لا تحويل تشغيليّ إليها دون قرار مالك بأثرٍ معروف (``docs/farmland/SUITABILITY_POLICY_IMPACT.md``).

نقيّ: بلا I/O ولا استيراد من الخدمات — الخدمات تبني سجلّاتها بمحمّلات هذا الملفّ من بياناتها.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum

# ── الكمّيّات والطرائق والمعاني ─────────────────────────────────────────────────


class Quantity(str, Enum):
    """الكمّيّة الفيزيائيّة التي تُقاس بها القيمة. قيمتان بكمّيّتين مختلفتين لا تُقارَنان."""

    SOIL_ECE = "soil_ece"  # موصليّة مستخلص عجينة التربة المشبعة (dS/m عند 25°م)
    IRRIGATION_WATER_ECW = "irrigation_water_ecw"  # موصليّة ماء الريّ (dS/m)
    SOIL_EC_DILUTION_EXTRACT = "soil_ec_dilution_extract"  # مستخلص 1:1 / 1:2.5 / 1:5
    BULK_SOIL_ECA = "bulk_soil_eca"  # موصليّة التربة الظاهريّة (حسّاس/EM38)
    SOIL_PH = "soil_ph"


SALINITY_QUANTITIES = frozenset(
    {
        Quantity.SOIL_ECE,
        Quantity.IRRIGATION_WATER_ECW,
        Quantity.SOIL_EC_DILUTION_EXTRACT,
        Quantity.BULK_SOIL_ECA,
    }
)


class MeasurementMethod(str, Enum):
    """طريقة قياس القيمة المرجعيّة كما يذكرها مصدرها (أو ``UNSPECIFIED`` إن سكت)."""

    SATURATION_EXTRACT_25C = "saturation_extract_25c"  # الإملاء الحرفيّ في soil-service
    WATER_SAMPLE_25C = "water_sample_25c"
    UNSPECIFIED = "unspecified"


#: What must be known before salt is leached (owner's rule, ADR-0062). Said wherever salinity is
#: told: a salinity figure alone never asks for more water.
LEACHING_CHECKS_AR = "لا يُبدأ الغسيل قبل التحقّق من الصرف ومنسوب الماء الأرضيّ والصوديوم"

#: The extracts an ECe limit is written for, in the laboratory's spelling and in soil-service's.
ECE_METHODS = frozenset({"saturated_paste", MeasurementMethod.SATURATION_EXTRACT_25C.value})

EC_METHOD_UNKNOWN_AR = (
    "لم يُعلَن أنّها بالعجينة المشبعة (ECe)، والمستخلصات المخفّفة تقرأ أقلّ منها؛ "
    "فالقيمة لا تنفي الملوحة"
)


def is_ece(method: object) -> bool:
    """Is this the name of a saturated-paste extract? Anything else, or nothing, is not."""
    return isinstance(method, str) and method in ECE_METHODS


def below_ece_limit(ec_dsm: float, limit_dsm: float, method: object) -> bool | None:
    """Is a soil EC at or below an ECe limit? ``None`` when that cannot be told.

    A diluted extract (1:1 … 1:5) of the same soil reads lower than ECe, so a low figure of
    another or an undeclared method rules nothing out; one above the limit still warns.
    """
    if ec_dsm > limit_dsm:
        return False
    return True if is_ece(method) and ec_dsm <= limit_dsm else None  # NaN is neither


class ValueMeaning(str, Enum):
    """ما **يعنيه** الرقم. قيمتان بمعنيين مختلفين لا تُقارَنان ولو تطابق الاسم والوحدة."""

    # Maas–Hoffman: ECe التي يبدأ بعدها تراجع الغلّة (a) + ميل التراجع (b، ٪ لكلّ dS/m).
    YIELD_DECLINE_CURVE = "yield_decline_curve"
    # الدرجة = 1 حتى ``full_score_fraction × limit`` ثمّ تهبط خطّيّاً إلى 0 **عند** الحدّ.
    ZERO_SCORE_LIMIT = "zero_score_limit"
    # حدّ إسقاط حاكم (pass/fail) في بطاقة المحصول: خارجه ⇒ N في محرّك البوّابات.
    GOVERNING_KNOCKOUT_LIMIT = "governing_knockout_limit"
    # نطاق تُعطى فيه الدرجة الكاملة.
    OPTIMUM_RANGE = "optimum_range"
    # نطاق مقبول تهبط الدرجة نحو صفرٍ عند حدّيه (``range_score``).
    ACCEPTABLE_RANGE_ZERO_AT_BOUNDS = "acceptable_range_zero_at_bounds"
    # نطاق إسقاط حاكم في بطاقة المحصول.
    GOVERNING_KNOCKOUT_RANGE = "governing_knockout_range"


class ResultType(str, Enum):
    """نوع ناتج السياسة — درجة ملاءمة ليست غلّة نسبيّة."""

    SUITABILITY_SCORE_0_1 = "suitability_score_0_1"
    EXPECTED_RELATIVE_YIELD_PCT = "expected_relative_yield_pct"


class SuitabilityPolicy(str, Enum):
    """السياسات المسمّاة. الخدمة تُعلن واحدةً صراحةً بدل أن تكون ضمنيّة في الشيفرة."""

    SUITABILITY_SCORE_LIMITING_FACTOR = "suitability_score_limiting_factor"
    SUITABILITY_SCORE_WEIGHTED = "suitability_score_weighted"
    EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN = "expected_relative_yield_maas_hoffman"


@dataclass(frozen=True)
class PolicySpec:
    """إعلان سياسة: ناتجها، ومعنى قيمة الملوحة التي تستهلكها، والكمّيّة، والتجميع، والتشغيل."""

    policy: SuitabilityPolicy
    result_type: ResultType
    salinity_meaning: ValueMeaning
    input_quantity: Quantity
    aggregation: str
    operational: bool
    description: str


POLICY_SPECS: Mapping[SuitabilityPolicy, PolicySpec] = {
    SuitabilityPolicy.SUITABILITY_SCORE_LIMITING_FACTOR: PolicySpec(
        policy=SuitabilityPolicy.SUITABILITY_SCORE_LIMITING_FACTOR,
        result_type=ResultType.SUITABILITY_SCORE_0_1,
        salinity_meaning=ValueMeaning.ZERO_SCORE_LIMIT,
        input_quantity=Quantity.SOIL_ECE,
        aggregation="min(factor scores) — Liebig limiting factor",
        operational=True,
        description=(
            "soil-service today: salinity factor 1.0 up to limit/2, linear to 0 at the limit; "
            "score = minimum of the available factors."
        ),
    ),
    SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED: PolicySpec(
        policy=SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED,
        result_type=ResultType.SUITABILITY_SCORE_0_1,
        salinity_meaning=ValueMeaning.ZERO_SCORE_LIMIT,
        input_quantity=Quantity.SOIL_ECE,
        aggregation="weighted sum (_WEIGHTS ph .25 / ec .35 / rain .20 / temp .20), capped 0.35 on hard fail",
        operational=True,
        description=(
            "sahool-platform today: same zero-at-limit salinity shape, weighted aggregation; "
            "a zero salinity or pH component caps the score at 0.35."
        ),
    ),
    SuitabilityPolicy.EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN: PolicySpec(
        policy=SuitabilityPolicy.EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN,
        result_type=ResultType.EXPECTED_RELATIVE_YIELD_PCT,
        salinity_meaning=ValueMeaning.YIELD_DECLINE_CURVE,
        input_quantity=Quantity.SOIL_ECE,
        aggregation="single factor: Yr = 100 - b*(ECe - a) for ECe > a, clamped to [0, 100]",
        operational=False,
        description=(
            "Documented reference policy (FAO-56 Table 23 / Maas & Hoffman 1977 values in the "
            "crop cards). Guidance, not a farm calibration; no service runs it operationally."
        ),
    ),
}


# ── المصادر والسجلّات ───────────────────────────────────────────────────────────

NOT_STATED = "not stated in source"


@dataclass(frozen=True)
class SourceRef:
    """من أين جاء الرقم: الأثر في المستودع، والمرجع المنشور، وإصداره، وأساس الكمّيّة."""

    source_id: str
    artifact: str  # مسار الملفّ في المستودع
    reference: str  # المرجع كما يذكره المصدر
    reference_version: str  # الإصدار/الجدول، أو NOT_STATED
    quantity_basis: str  # «declared» إن سمّى المصدر الكمّيّة، وإلّا كيف استُنتجت

    def __post_init__(self) -> None:
        for name in ("source_id", "artifact", "reference", "reference_version", "quantity_basis"):
            if not str(getattr(self, name)).strip():
                raise ValueError(f"SourceRef.{name} must be non-empty")


class SalinityQuantityMismatch(ValueError):
    """رفض صريح لخلط كمّيّتين (مثلاً ECe للتربة مع ECw لماء الريّ)."""


def _finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(value).__name__}")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


def _require_salinity_quantity(quantity: Quantity) -> None:
    if not isinstance(quantity, Quantity):
        raise TypeError(f"quantity must be a Quantity, got {type(quantity).__name__}")
    if quantity not in SALINITY_QUANTITIES:
        raise SalinityQuantityMismatch(f"{quantity.value} is not a salinity quantity")


@dataclass(frozen=True)
class YieldDeclineCurve:
    """Maas–Hoffman: لا تراجع حتى ``threshold``، ثمّ ``slope`` ٪ لكلّ dS/m فوقه."""

    crop: str
    threshold_ds_m: float
    slope_pct_per_ds_m: float
    quantity: Quantity
    method: MeasurementMethod
    source: SourceRef
    note: str = ""
    meaning: ValueMeaning = ValueMeaning.YIELD_DECLINE_CURVE

    def __post_init__(self) -> None:
        _require_salinity_quantity(self.quantity)
        if self.meaning is not ValueMeaning.YIELD_DECLINE_CURVE:
            raise ValueError("YieldDeclineCurve.meaning is fixed to YIELD_DECLINE_CURVE")
        if _finite("threshold_ds_m", self.threshold_ds_m) < 0:
            raise ValueError("threshold_ds_m must be >= 0")
        if _finite("slope_pct_per_ds_m", self.slope_pct_per_ds_m) <= 0:
            raise ValueError("slope_pct_per_ds_m must be > 0")

    def values(self) -> tuple[float, ...]:
        return (float(self.threshold_ds_m), float(self.slope_pct_per_ds_m))

    @property
    def unit(self) -> str:
        return "a: dS/m; b: % per dS/m"


@dataclass(frozen=True)
class ZeroScoreLimit:
    """الدرجة 1 حتى ``full_score_fraction × limit`` ثمّ خطّيّاً إلى 0 **عند** ``limit``."""

    crop: str
    limit_ds_m: float
    quantity: Quantity
    method: MeasurementMethod
    source: SourceRef
    full_score_fraction: float = 0.5
    note: str = ""
    meaning: ValueMeaning = ValueMeaning.ZERO_SCORE_LIMIT

    def __post_init__(self) -> None:
        _require_salinity_quantity(self.quantity)
        if self.meaning is not ValueMeaning.ZERO_SCORE_LIMIT:
            raise ValueError("ZeroScoreLimit.meaning is fixed to ZERO_SCORE_LIMIT")
        if _finite("limit_ds_m", self.limit_ds_m) <= 0:
            raise ValueError("limit_ds_m must be > 0")
        if not 0 <= _finite("full_score_fraction", self.full_score_fraction) < 1:
            raise ValueError("full_score_fraction must be in [0, 1)")

    def values(self) -> tuple[float, ...]:
        return (float(self.limit_ds_m), float(self.full_score_fraction))

    @property
    def unit(self) -> str:
        return "dS/m (fraction dimensionless)"


@dataclass(frozen=True)
class KnockoutLimit:
    """حدّ أعلى حاكم (pass/fail) — يُسقِط المحصول فوقه، لا يصف تراجعاً تدريجيّاً."""

    crop: str
    max_value: float
    quantity: Quantity
    method: MeasurementMethod
    source: SourceRef
    note: str = ""
    meaning: ValueMeaning = ValueMeaning.GOVERNING_KNOCKOUT_LIMIT

    def __post_init__(self) -> None:
        _require_salinity_quantity(self.quantity)
        if self.meaning is not ValueMeaning.GOVERNING_KNOCKOUT_LIMIT:
            raise ValueError("KnockoutLimit.meaning is fixed to GOVERNING_KNOCKOUT_LIMIT")
        _finite("max_value", self.max_value)

    def values(self) -> tuple[float, ...]:
        return (float(self.max_value),)

    @property
    def unit(self) -> str:
        return "dS/m"


_RANGE_MEANINGS = frozenset(
    {
        ValueMeaning.OPTIMUM_RANGE,
        ValueMeaning.ACCEPTABLE_RANGE_ZERO_AT_BOUNDS,
        ValueMeaning.GOVERNING_KNOCKOUT_RANGE,
    }
)


@dataclass(frozen=True)
class ValueRange:
    """نطاق [low, high] بمعنى مسمّى (أمثل / مقبول بصفر عند الحدّين / إسقاط حاكم)."""

    crop: str
    meaning: ValueMeaning
    low: float
    high: float
    quantity: Quantity
    method: MeasurementMethod
    source: SourceRef
    note: str = ""

    def __post_init__(self) -> None:
        if self.meaning not in _RANGE_MEANINGS:
            raise ValueError(f"{self.meaning} is not a range meaning")
        if not isinstance(self.quantity, Quantity):
            raise TypeError("quantity must be a Quantity")
        if _finite("low", self.low) > _finite("high", self.high):
            raise ValueError("low must be <= high")

    def values(self) -> tuple[float, ...]:
        return (float(self.low), float(self.high))

    @property
    def unit(self) -> str:
        return "pH units" if self.quantity is Quantity.SOIL_PH else "dS/m"


ContractRecord = YieldDeclineCurve | ZeroScoreLimit | KnockoutLimit | ValueRange


# ── القراءات والسياسة المرجعيّة ────────────────────────────────────────────────


@dataclass(frozen=True)
class SalinityReading:
    """قراءة ملوحة موسومة بكمّيّتها. رقمٌ عارٍ لا يدخل سياسةً — الكمّيّة شرط لا تعليق."""

    value_ds_m: float
    quantity: Quantity
    method: MeasurementMethod = MeasurementMethod.UNSPECIFIED

    def __post_init__(self) -> None:
        _require_salinity_quantity(self.quantity)
        if _finite("value_ds_m", self.value_ds_m) < 0:
            raise ValueError("value_ds_m must be >= 0")


def ensure_same_quantity(actual: Quantity, expected: Quantity, *, context: str = "") -> None:
    """يرفع ``SalinityQuantityMismatch`` إن اختلفت الكمّيّتان (ECe ≠ ECw ≠ ECa ≠ 1:5)."""
    if actual is not expected:
        where = f" ({context})" if context else ""
        raise SalinityQuantityMismatch(
            f"cannot mix {actual.value} with {expected.value}{where}; convert explicitly first"
        )


def require_ece_method(method: MeasurementMethod) -> None:
    """Only legacy unspecified and saturated-paste ECe methods may enter soil scoring."""
    if (
        method is not MeasurementMethod.UNSPECIFIED
        and method is not MeasurementMethod.SATURATION_EXTRACT_25C
    ):
        raise SalinityQuantityMismatch("unsupported soil ECe measurement method")


def policy_input_value(policy: SuitabilityPolicy, reading: SalinityReading) -> float:
    """يُسلّم الرقم لسياسة **فقط** إن طابقت كمّيّة القراءة كمّيّة السياسة المعلنة."""
    if not isinstance(reading, SalinityReading):
        raise TypeError("a SalinityReading (value + quantity) is required, not a bare number")
    spec = POLICY_SPECS[policy]
    ensure_same_quantity(reading.quantity, spec.input_quantity, context=policy.value)
    if spec.input_quantity is Quantity.SOIL_ECE:
        require_ece_method(reading.method)
    return float(reading.value_ds_m)


def expected_relative_yield_maas_hoffman(
    reading: SalinityReading, curve: YieldDeclineCurve
) -> float:
    """السياسة المرجعيّة: Yr = 100 − b·(ECe − a) لـ ECe > a، مثبّتة في [0, 100]."""
    return 100.0 - yield_loss_pct(reading, curve)


def yield_loss_pct(reading: SalinityReading, curve: YieldDeclineCurve) -> float:
    """Shared curve arithmetic for the reference and the existing variety loss estimate."""
    if not isinstance(curve, YieldDeclineCurve):
        raise TypeError("curve must be a YieldDeclineCurve (a yield-decline threshold + slope)")
    if not isinstance(reading, SalinityReading):
        raise TypeError("a SalinityReading is required")
    ensure_same_quantity(reading.quantity, Quantity.SOIL_ECE, context="yield loss")
    ensure_same_quantity(reading.quantity, curve.quantity, context=f"curve {curve.crop}")
    require_ece_method(reading.method)
    require_ece_method(curve.method)
    excess = max(0.0, reading.value_ds_m - curve.threshold_ds_m)
    return min(100.0, curve.slope_pct_per_ds_m * excess)


def maas_hoffman_ece_at_relative_yield(
    curve: YieldDeclineCurve, relative_yield_pct: float
) -> float:
    """ECe التي تُعطي غلّةً نسبيّة معيّنة (معكوس الصيغة) — 50٪ و0٪ لجدول الأثر."""
    yr = _finite("relative_yield_pct", relative_yield_pct)
    if not 0 <= yr <= 100:
        raise ValueError("relative_yield_pct must be in [0, 100]")
    return curve.threshold_ds_m + (100.0 - yr) / curve.slope_pct_per_ds_m


# ── المحمّلات: تُحوّل بيانات كلّ مصدر إلى سجلّات العقد دون تغيير أيّ رقم ────────


def records_from_zero_score_profiles(
    rows: Iterable[tuple[str, float, tuple[float, float], tuple[float, float]]],
    source: SourceRef,
    *,
    quantity: Quantity = Quantity.SOIL_ECE,
    method: MeasurementMethod = MeasurementMethod.UNSPECIFIED,
    note: str = "",
) -> list[ContractRecord]:
    """صفوف ``(crop, ec_limit, ph_optimum, ph_acceptable)`` لسياسة «صفر عند الحدّ»."""
    out: list[ContractRecord] = []
    for crop, ec_limit, ph_opt, ph_ok in rows:
        out.append(ZeroScoreLimit(crop, ec_limit, quantity, method, source, note=note))
        out.append(
            ValueRange(
                crop,
                ValueMeaning.OPTIMUM_RANGE,
                ph_opt[0],
                ph_opt[1],
                Quantity.SOIL_PH,
                MeasurementMethod.UNSPECIFIED,
                source,
            )
        )
        out.append(
            ValueRange(
                crop,
                ValueMeaning.ACCEPTABLE_RANGE_ZERO_AT_BOUNDS,
                ph_ok[0],
                ph_ok[1],
                Quantity.SOIL_PH,
                MeasurementMethod.UNSPECIFIED,
                source,
            )
        )
    return out


def crop_card_source(card: Mapping, artifact: str) -> SourceRef:
    """مرجع كتلة ``salinity`` في بطاقة: المرجع حرفيّاً، والإصدار فقط إن ذكره المصدر."""
    reference = str((card.get("salinity") or {}).get("source") or "").strip() or NOT_STATED
    low = reference.lower()
    cites_table = ("fao-56 table 23" in low or "fao-56 t23" in low) and "not in fao-56" not in low
    version = "FAO-56 (Allen et al. 1998) Table 23" if cites_table else NOT_STATED
    return SourceRef(
        source_id=f"crop_card:{card.get('crop_id')}",
        artifact=artifact,
        reference=reference,
        reference_version=version,
        quantity_basis="declared: field threshold_ece_ds_m (soil saturation-extract ECe)",
    )


def records_from_crop_card(card: Mapping, artifact: str) -> list[ContractRecord]:
    """سجلّات بطاقة محصول: منحنى Maas–Hoffman + حدود ``governing`` الحاكمة (بمعانيها)."""
    crop = str(card["crop_id"])
    src = crop_card_source(card, artifact)
    out: list[ContractRecord] = []
    sal = card.get("salinity") or {}
    a, b = sal.get("threshold_ece_ds_m"), sal.get("slope_pct_per_ds_m")
    if a is not None and b is not None:
        indicative = src.reference_version == NOT_STATED
        out.append(
            YieldDeclineCurve(
                crop,
                a,
                b,
                Quantity.SOIL_ECE,
                MeasurementMethod.SATURATION_EXTRACT_25C,
                src,
                note="indicative literature value, not FAO-56 Table 23" if indicative else "",
            )
        )
    gov = card.get("governing") or {}
    gov_src = SourceRef(
        source_id=f"crop_card:{crop}:governing",
        artifact=artifact,
        reference="; ".join(
            str((gov.get(k) or {}).get("source") or NOT_STATED) for k in ("ece_ds_m", "ph")
        ),
        reference_version=NOT_STATED,
        quantity_basis="declared: field names ece_ds_m / ph under governing",
    )
    ece = gov.get("ece_ds_m") or {}
    if ece.get("max") is not None:
        out.append(
            KnockoutLimit(
                crop,
                ece["max"],
                Quantity.SOIL_ECE,
                MeasurementMethod.SATURATION_EXTRACT_25C,
                gov_src,
            )
        )
    ph = gov.get("ph") or {}
    if ph.get("min") is not None and ph.get("max") is not None:
        out.append(
            ValueRange(
                crop,
                ValueMeaning.GOVERNING_KNOCKOUT_RANGE,
                ph["min"],
                ph["max"],
                Quantity.SOIL_PH,
                MeasurementMethod.UNSPECIFIED,
                gov_src,
            )
        )
    return out


# ── الخلافات بين المصادر: الموثّق يمرّ، غير الموثّق يُسقِط ─────────────────────


@dataclass(frozen=True)
class Divergence:
    """أرقام مختلفة لـ(محصول، معنى، كمّيّة) واحدة عبر مصدرين أو أكثر."""

    crop: str
    meaning: ValueMeaning
    quantity: Quantity
    values_by_source: tuple[tuple[str, tuple[float, ...]], ...]

    @property
    def key(self) -> tuple[str, ValueMeaning]:
        return (self.crop, self.meaning)


@dataclass(frozen=True)
class DocumentedDivergence:
    """خلاف معروف: الأرقام **المثبّتة** لكلّ مصدر + السبب. أيّ تغيير في الأرقام يُسقِط التوثيق."""

    values: Mapping[str, tuple[float, ...]]
    reason: str


_SOIL = "soil-service:soil_science.CROP_PROFILES"
_PLATFORM = "sahool-platform:api.crop_suitability.CROP_TOLERANCES"
_INTRO = "sahool-platform:api.crop_introduction._INTRO_TOLERANCE"

# كلّ خلافٍ معروف بأرقامه وسببه. إضافة مدخل هنا **توثيق** لا حلّ: الأرقام تبقى كما هي حتى قرار
# المالك (انتقال بأثر معروف أو معايرة محلّيّة). المدخل البائت (لم يعد خلافاً) يُسقِط، وكذلك
# خلافٌ تغيّرت أرقامه عمّا وُثِّق (نسخ 6.8 إلى أحد الحدّين الصفريّين مثلاً).
DOCUMENTED_DIVERGENCES: Mapping[tuple[str, ValueMeaning], DocumentedDivergence] = {
    ("sorghum", ValueMeaning.ZERO_SCORE_LIMIT): DocumentedDivergence(
        values={_SOIL: (8.0, 0.5), _PLATFORM: (6.5, 0.5)},
        reason=(
            "soil-service 8.0 vs platform 6.5 dS/m: both are zero-score limits (score reaches 0 "
            "at the value), neither is the FAO-56 Table 23 yield-decline threshold (6.8, slope "
            "16 %/dS/m in sorghum.yaml). Kept unchanged pending the owner's choice of a "
            "known-impact transition or a local calibration; impact in "
            "docs/farmland/SUITABILITY_POLICY_IMPACT.md."
        ),
    ),
    ("date_palm", ValueMeaning.ACCEPTABLE_RANGE_ZERO_AT_BOUNDS): DocumentedDivergence(
        values={_SOIL: (6.5, 9.0), _PLATFORM: (6.0, 9.0), _INTRO: (6.0, 9.0)},
        reason=(
            "pH acceptable lower bound: soil-service 6.5 vs platform (crop-suitability and "
            "crop-introduction) 6.0, so pH 6.5 scores 0 in soil-service and inside the tolerable "
            "range on the platform (PHASE2 baseline flip). Kept unchanged pending owner decision."
        ),
    ),
}


class ConflictingSourceRecords(ValueError):
    """مصدرٌ واحد أعطى رقمين مختلفين لـ(محصول، معنى، كمّيّة) واحدة — خلافٌ داخل المصدر."""


def find_divergences(records: Iterable[ContractRecord]) -> list[Divergence]:
    """يجمع السجلّات بـ(محصول، معنى، كمّيّة) ويُعيد كلّ مجموعة اختلفت أرقامها.

    لا يقارن معنيين مختلفين (حدّ صفريّ ≠ عتبة تراجع غلّة) ولا كمّيّتين مختلفتين (ECe ≠ ECw):
    هذا هو العقد — الرقمان المختلفا المعنى ليسا «خلافاً» يُوثَّق بل شيئين مختلفين.

    يرفع ``ConflictingSourceRecords`` إن أعطى مصدرٌ واحد قيمتين مختلفتين للمفتاح نفسه (صفّ
    محصولٍ مكرّر في ``CROP_TOLERANCES`` مثلاً): الكتابة الأخيرة كانت ستُخفي الخلاف عن التدقيق
    بينما تستعمل الخدمة الصفّين. التكرار المتطابق القيم لا يُخفي شيئاً فيُقبَل.
    """
    groups: dict[tuple[str, ValueMeaning, Quantity], dict[str, tuple[float, ...]]] = {}
    for rec in records:
        key = (rec.crop, rec.meaning, rec.quantity)
        by_src = groups.setdefault(key, {})
        sid, vals = rec.source.source_id, rec.values()
        if sid in by_src and by_src[sid] != vals:
            raise ConflictingSourceRecords(
                f"{sid} gives two values for {rec.crop}/{rec.meaning.value}/"
                f"{rec.quantity.value}: {by_src[sid]} and {vals}"
            )
        by_src[sid] = vals
    out = []
    for (crop, meaning, quantity), by_src in sorted(
        groups.items(), key=lambda kv: (kv[0][0], kv[0][1].value, kv[0][2].value)
    ):
        if len(set(by_src.values())) > 1:
            out.append(Divergence(crop, meaning, quantity, tuple(sorted(by_src.items()))))
    return out


def compare_records(a: ContractRecord, b: ContractRecord) -> bool:
    """هل يتطابق رقما سجلّين؟ يرفض صراحةً مقارنة معنيين أو كمّيّتين مختلفتين."""
    if a.meaning is not b.meaning:
        raise ValueError(
            f"cannot compare {a.meaning.value} with {b.meaning.value}: different meanings"
        )
    ensure_same_quantity(a.quantity, b.quantity, context=f"{a.crop}/{a.meaning.value}")
    return a.values() == b.values()


@dataclass(frozen=True)
class DivergenceAudit:
    documented: tuple[Divergence, ...]
    undocumented: tuple[Divergence, ...]
    stale: tuple[tuple[str, ValueMeaning], ...]  # موثّق لكنّه لم يعد خلافاً

    @property
    def ok(self) -> bool:
        return not self.undocumented and not self.stale


def audit_divergences(
    records: Iterable[ContractRecord],
    documented: Mapping[tuple[str, ValueMeaning], DocumentedDivergence] = DOCUMENTED_DIVERGENCES,
) -> DivergenceAudit:
    """يصنّف الخلافات: الموثّق بأرقامه وسببه يمرّ؛ غير الموثّق أو المتغيّر أو البائت يُسقِط."""
    for key, entry in documented.items():
        if not str(entry.reason).strip():
            raise ValueError(f"documented divergence {key} has no reason")
    found = find_divergences(records)
    keys = {d.key for d in found}

    def _matches(d: Divergence) -> bool:
        entry = documented.get(d.key)
        return entry is not None and dict(d.values_by_source) == dict(entry.values)

    return DivergenceAudit(
        documented=tuple(d for d in found if _matches(d)),
        undocumented=tuple(d for d in found if not _matches(d)),
        stale=tuple(
            sorted((k for k in documented if k not in keys), key=lambda k: (k[0], k[1].value))
        ),
    )


# ── تطابق المعنيين: حدّ صفريّ يساوي عتبة بداية التراجع للمحصول نفسه ──────────────
# ``find_divergences`` لا يقارن معنيين مختلفين — وهذا صحيح للخلافات، لكنّه يُعمي عن الخلط الذي
# وقع فعلاً: حدّ درجة صفريّة **يساوي حرفيّاً** عتبة Maas–Hoffman (بداية تراجع الغلّة) لنفس
# المحصول والكمّيّة يُرجَّح أنّه نُسِخ منها إلى صيغة «صفر عند الحدّ» — فالدرجة الحاليّة تبلغ 0
# حيث تتوقّع المرجعيّة أن تبدأ الغلّة بالتراجع (Yr = 100٪). هذا تقرير عابر للمعنى لا مقارنة.


@dataclass(frozen=True)
class MeaningCoincidence:
    """``ZeroScoreLimit.limit_ds_m`` == ``YieldDeclineCurve.threshold_ds_m`` لمحصولٍ وكمّيّةٍ واحدة."""

    crop: str
    quantity: Quantity
    zero_score_source: str
    limit_ds_m: float
    curve_source: str
    curve_reference_version: str
    threshold_ds_m: float

    @property
    def key(self) -> tuple[str, str]:
        return (self.crop, self.zero_score_source)


def find_meaning_coincidences(records: Iterable[ContractRecord]) -> list[MeaningCoincidence]:
    """كلّ حدّ درجة صفريّة يساوي عتبة بداية تراجع الغلّة لنفس (المحصول، الكمّيّة)."""
    recs = list(records)
    curves: dict[tuple[str, Quantity], list[YieldDeclineCurve]] = {}
    for rec in recs:
        if isinstance(rec, YieldDeclineCurve):
            curves.setdefault((rec.crop, rec.quantity), []).append(rec)
    out: list[MeaningCoincidence] = []
    for rec in recs:
        if not isinstance(rec, ZeroScoreLimit):
            continue
        for curve in curves.get((rec.crop, rec.quantity), ()):
            if math.isclose(rec.limit_ds_m, curve.threshold_ds_m, rel_tol=0.0, abs_tol=1e-9):
                out.append(
                    MeaningCoincidence(
                        crop=rec.crop,
                        quantity=rec.quantity,
                        zero_score_source=rec.source.source_id,
                        limit_ds_m=float(rec.limit_ds_m),
                        curve_source=curve.source.source_id,
                        curve_reference_version=curve.source.reference_version,
                        threshold_ds_m=float(curve.threshold_ds_m),
                    )
                )
    return sorted(set(out), key=lambda c: (c.crop, c.zero_score_source, c.curve_source))


@dataclass(frozen=True)
class DocumentedCoincidence:
    """تطابق معروف: الحدّ **المثبّت** + السبب. تغيّر الرقم أو زوال التطابق يُسقِط التوثيق."""

    limit_ds_m: float
    reason: str


_CONFLATION_REASON = (
    "zero-score limit equals this crop's crop-card yield-decline threshold a (Maas-Hoffman onset "
    "of decline): probably copied from the threshold into a zero-at-limit formula, so the current "
    "salinity component reaches 0 where the reference expects yield to START falling (Yr = 100 "
    "%). Number kept "
    "unchanged pending the owner's choice of a known-impact transition or a local calibration; "
    "impact in docs/farmland/SUITABILITY_POLICY_IMPACT.md."
)

# كلّ تطابقٍ معروف بين حدّ صفريّ وعتبة بداية التراجع، بحدّه المثبّت وسببه. التوثيق لا يُصحّح
# الرقم — يجعل الخلط المرجَّح مرئيّاً للمالك بدل أن يختبئ خلف «معنيان مختلفان لا يُقارَنان».
DOCUMENTED_MEANING_COINCIDENCES: Mapping[tuple[str, str], DocumentedCoincidence] = {
    ("wheat", _SOIL): DocumentedCoincidence(6.0, _CONFLATION_REASON),
    ("tomato", _SOIL): DocumentedCoincidence(2.5, _CONFLATION_REASON),
    ("wheat", _PLATFORM): DocumentedCoincidence(6.0, _CONFLATION_REASON),
    ("barley", _PLATFORM): DocumentedCoincidence(8.0, _CONFLATION_REASON),
    ("tomato", _PLATFORM): DocumentedCoincidence(2.5, _CONFLATION_REASON),
    ("potato", _PLATFORM): DocumentedCoincidence(1.7, _CONFLATION_REASON),
    ("onion", _PLATFORM): DocumentedCoincidence(1.2, _CONFLATION_REASON),
    ("alfalfa", _PLATFORM): DocumentedCoincidence(2.0, _CONFLATION_REASON),
    ("cucumber", _INTRO): DocumentedCoincidence(2.5, _CONFLATION_REASON),
}


@dataclass(frozen=True)
class CoincidenceAudit:
    documented: tuple[MeaningCoincidence, ...]
    undocumented: tuple[MeaningCoincidence, ...]
    stale: tuple[tuple[str, str], ...]  # موثّق لكنّه لم يعد تطابقاً

    @property
    def ok(self) -> bool:
        return not self.undocumented and not self.stale


def audit_meaning_coincidences(
    records: Iterable[ContractRecord],
    documented: Mapping[tuple[str, str], DocumentedCoincidence] = DOCUMENTED_MEANING_COINCIDENCES,
) -> CoincidenceAudit:
    """الموثّق بحدّه وسببه يمرّ؛ تطابقٌ جديد (نسخ 6.8 إلى حدّ صفريّ مثلاً) أو بائت يُسقِط."""
    for key, entry in documented.items():
        if not str(entry.reason).strip():
            raise ValueError(f"documented coincidence {key} has no reason")
    found = find_meaning_coincidences(records)
    keys = {c.key for c in found}

    def _matches(c: MeaningCoincidence) -> bool:
        entry = documented.get(c.key)
        return entry is not None and math.isclose(
            entry.limit_ds_m, c.limit_ds_m, rel_tol=0.0, abs_tol=1e-9
        )

    return CoincidenceAudit(
        documented=tuple(c for c in found if _matches(c)),
        undocumented=tuple(c for c in found if not _matches(c)),
        stale=tuple(sorted(k for k in documented if k not in keys)),
    )
