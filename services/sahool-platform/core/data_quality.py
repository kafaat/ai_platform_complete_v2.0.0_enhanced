"""core/data_quality.py — سجلّ سياسات جودة البيانات + مُقيّمها (منطق صرف، pure).

خارطة الطريق: #12 — قواعد جودة البيانات (Data Quality Rules).

المبدأ:
  • هذا هو **السجلّ الوحيد** لسياسات تحقّق جودة البيانات في المنصّة — مصدر واحد
    للحقيقة. بدل نمط «if ndvi < 0» المُبعثَر في مسارات الاستيعاب/الحساب، تُعلَن
    سياسات التحقّق كـ«بيانات» (QualityRule) ويُطبّقها مُقيّم عامّ (evaluate_record).
  • هكذا تُضاف/تُعدّل القواعد دون لمس الكود — توسّع ميتاداتا-مُوجَّه (metadata-driven).
  • المنطق **نقيّ** (لا شبكة، لا قاعدة) — يُختبَر offline بالكامل، ولا يرمي
    استثناءً على سجلّ سيّئ مهما كان (صدق: التحقّق لا يُسقِط المسار).

⚠ الحدود أدناه **حدود صحّة فيزيائيّة** (physical validity ranges) — وقائع
لا جدال فيها (مثلاً NDVI رياضيّاً ضمن [-1, 1]). ليست عتبات **معايرة زراعيّة**
(agronomic calibration) — تلك تحتاج معايرة ميدانيّة ولا نخترعها هنا.

ملاحظة (متابعة لاحقاً): ربط هذا السجلّ فعليّاً بنقاط الاستيعاب/الحساب — أي
استدعاء evaluate_record بدل الـ«if» السطريّة — هو **عمل لاحق**؛ هذه الدفعة
تُسلّم السجلّ + المُقيّم فقط.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime

from core.canonical_field_state import DecisionScope
from core.sensor_intake import DERIVED_CODES, MEASUREMENT_CODES, measurement_catalog
from shared.agronomy.numeric_validation import NumericInputError, finite_number
from shared.soil_sampling_guidance import sample_currency_limitation

# مجموعة الفحوص المدعومة (ثابتة وصغيرة).
_CHECKS = frozenset({"range", "min", "max", "not_null"})
# درجات الخطورة المتاحة.
_SEVERITIES = frozenset({"info", "warning", "critical"})


@dataclass(frozen=True)
class QualityRule:
    """قاعدة جودة بيانات واحدة — تُعلَن كبيانات لا ككود.

    الحقول:
      • id        — معرّف فريد للقاعدة (للتتبّع والميتاداتا).
      • field     — اسم المقياس في السجلّ (مثل "ndvi").
      • check     — نوع الفحص: range | min | max | not_null.
      • low/high  — حدود الفحص (حسب نوعه)؛ None حيث لا تنطبق.
      • severity  — درجة الخطورة: info | warning | critical.
      • message_ar — رسالة عربيّة تُعرَض عند المخالفة.
    """

    id: str
    field: str
    check: str
    low: float | None = None
    high: float | None = None
    severity: str = "warning"
    message_ar: str = ""


# ─── السجلّ المبدئيّ — حدود صحّة فيزيائيّة فقط (لا معايرة زراعيّة) ──────
# NDVI/NDRE/SAVI: نِسَب طيفيّة مُعرَّفة رياضيّاً ضمن [-1, 1] — أيّ قيمة خارجها
# خطأ قياس/حساب لا واقع فيزيائيّ. (مؤشّرات الانعكاس المعيّرة محصورة بحكم تعريفها.)
# رطوبة التربة/الهواء %: نِسَب مئويّة ⇒ ضمن [0, 100] بالضرورة.
# الحرارة °م: حدود فيزيائيّة لسطح الأرض — أدنى رقم قياسيّ عالميّ ≈ -89.2°م
#   (محطّة فوستوك، أنتاركتيكا) وأعلى ≈ 56.7°م (وادي الموت)؛ نتبنّى [-90, 60]
#   كنطاق صحّة سخيّ. قيمة خارجه ⇒ خطأ مستشعر مؤكَّد.
_RULES: list[QualityRule] = [
    QualityRule(
        id="ndvi_physical_range",
        field="ndvi",
        check="range",
        low=-1.0,
        high=1.0,
        severity="critical",
        message_ar="قيمة NDVI خارج المدى الفيزيائيّ [-1, 1] — خطأ قياس/حساب.",
    ),
    QualityRule(
        id="ndre_physical_range",
        field="ndre",
        check="range",
        low=-1.0,
        high=1.0,
        severity="critical",
        message_ar="قيمة NDRE خارج المدى الفيزيائيّ [-1, 1] — خطأ قياس/حساب.",
    ),
    QualityRule(
        id="savi_physical_range",
        field="savi",
        check="range",
        low=-1.0,
        high=1.0,
        severity="critical",
        message_ar="قيمة SAVI خارج المدى الفيزيائيّ [-1, 1] — خطأ قياس/حساب.",
    ),
    QualityRule(
        id="soil_moisture_pct_range",
        field="soil_moisture_pct",
        check="range",
        low=0.0,
        high=100.0,
        severity="warning",
        message_ar="رطوبة التربة (%) خارج المدى [0, 100] — نسبة مئويّة غير صالحة.",
    ),
    QualityRule(
        id="humidity_pct_range",
        field="humidity_pct",
        check="range",
        low=0.0,
        high=100.0,
        severity="warning",
        message_ar="الرطوبة النسبيّة (%) خارج المدى [0, 100] — نسبة مئويّة غير صالحة.",
    ),
    QualityRule(
        id="temperature_c_physical_range",
        field="temperature_c",
        check="range",
        low=-90.0,
        high=60.0,
        severity="warning",
        message_ar="الحرارة (°م) خارج المدى الفيزيائيّ [-90, 60] — خطأ مستشعر مرجَّح.",
    ),
]


def _is_number(value: object) -> bool:
    """هل القيمة عدد صالح للفحوص الرقميّة؟ (نستبعد bool لأنّه فرع من int)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    # NaN fails every range comparison and would otherwise silently pass.
    try:
        return math.isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False


def _violation(rule: QualityRule, value: object) -> dict:
    """يبني قاموس مخالفة موحّد من قاعدة وقيمة."""
    return {
        "rule_id": rule.id,
        "field": rule.field,
        "value": value,
        "severity": rule.severity,
        "message_ar": rule.message_ar,
    }


def _check_fails(rule: QualityRule, value: float) -> bool:
    """يُطبّق فحص القاعدة على قيمة رقميّة ويُعيد True عند المخالفة."""
    if rule.check == "range":
        return (rule.low is not None and value < rule.low) or (
            rule.high is not None and value > rule.high
        )
    if rule.check == "min":
        return rule.low is not None and value < rule.low
    if rule.check == "max":
        return rule.high is not None and value > rule.high
    # not_null تُعالَج قبل فحص القيمة الرقميّة (انظر evaluate_record).
    return False


def evaluate_record(record: dict, rules: list[QualityRule] | None = None) -> list[dict]:
    """يُقيّم سجلّاً واحداً مقابل القواعد ويُعيد قائمة المخالفات.

    السلوك:
      • القاعدة التي **يغيب** حقلها عن السجلّ تُتجاوَز بصمت — لا تلفيق لقراءة
        غير متوفّرة (صدق/graceful).
      • "not_null": تُخالَف إن كان الحقل حاضراً وقيمته None.
      • الفحوص الرقميّة (range/min/max): إن كانت القيمة **غير رقميّة** (نصّ، None…)
        نُسجّلها مخالفةً بدرجة خطورة القاعدة — قيمة غير قابلة للتحقّق خطأ بحدّ ذاته.
      • نقيّ تماماً: لا يرمي استثناءً مهما كان السجلّ سيّئاً.

    كلّ مخالفة قاموس: {"rule_id","field","value","severity","message_ar"}.
    """
    active = _RULES if rules is None else rules
    violations: list[dict] = []
    for rule in active:
        if rule.field not in record:
            continue  # حقل غائب ⇒ لا قراءة نُلفّقها.
        value = record[rule.field]

        if rule.check == "not_null":
            if value is None:
                violations.append(_violation(rule, value))
            continue

        # فحص رقميّ: قيمة غير رقميّة = مخالفة (لا يمكن التحقّق منها).
        if not _is_number(value):
            violations.append(_violation(rule, value))
            continue

        if _check_fails(rule, float(value)):
            violations.append(_violation(rule, value))

    return violations


def list_rules() -> list[dict]:
    """استبطان الميتاداتا — يُعيد كلّ قاعدة كقاموس (للعرض/التوثيق)."""
    return [
        {
            "id": r.id,
            "field": r.field,
            "check": r.check,
            "low": r.low,
            "high": r.high,
            "severity": r.severity,
            "message_ar": r.message_ar,
        }
        for r in _RULES
    ]


def rules_for(field: str) -> list[QualityRule]:
    """يُعيد قواعد حقل بعينه (مثلاً كلّ قواعد "ndvi")."""
    return [r for r in _RULES if r.field == field]


# ────────────────────────────────────────────────────────────────────────────
# Verified coverage for the existing observation matrix, never a prescription.
# ────────────────────────────────────────────────────────────────────────────

# Matrix codes are assigned to readers, never to a user-supplied file or a UI control.
OBSERVATION_READERS = {
    "O1": "active_season.cultivar",
    "O2": "active_season.sowing_date",
    "O5": "field.area_ha",
    "P1": "canonical_phenology.agronomist_observation",
    "S3": "approved_soil.ec_dsm",
    "S4": "approved_soil.ph",
    "S7": "approved_soil.organic_matter_pct",
    "S8": "approved_soil.hydrometer_fractions",
    "I3": "active_sources.water_ec_ds_m",
    "I4": "active_sources.certified_lab_ph",
    "L3": "recorded_sprays.phi",
    **{
        code: "derived." + code if code in DERIVED_CODES else "field_measurements." + code
        for code in sorted(MEASUREMENT_CODES)
    },
}


CONTEXT_ONLY = frozenset(r["code"] for r in measurement_catalog() if r["usage"] != "field")


@dataclass(frozen=True)
class FieldObservations:
    scope: DecisionScope
    # An observable is present only if accepted by its authoritative reader.
    evidence: tuple[tuple[str, str], ...]
    context_only: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.scope.tenant_id


def measurement(value, *, minimum=None, maximum=None) -> float | None:
    """An optional owner reading must already be numeric. Preserve explicit zeros."""
    if type(value) not in (float, int):
        return None
    try:
        number = finite_number(value, "measurement")
    except NumericInputError:
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def nonnegative(value) -> bool:
    return measurement(value, minimum=0) is not None


def _soil_observations(scope, soil, as_of):
    accepted = {}
    for analyte, unit, ceiling, method in (
        ("ec_dsm", "dS/m", None, None),
        ("ph", "1", 14, None),
        ("organic_matter_pct", "%", 100, "walkley_black"),
        ("sand_pct", "%", 100, "hydrometer"),
        ("silt_pct", "%", 100, "hydrometer"),
        ("clay_pct", "%", 100, "hydrometer"),
    ):
        row = soil.get(analyte)
        if not row:
            continue
        scope.check(row)
        method_code = str(row.get("method_code") or "").strip().casefold()
        if (
            row.get("available") is True
            and row.get("whole_field_review") is True
            and row.get("analyte") == analyte
            and row.get("unit") == unit
            and (method is None or method_code.replace("-", "_").replace(" ", "_") == method)
            and row.get("sampled_on_source") == "sampled_on"
            and row.get("result_id")
            and sample_currency_limitation(row.get("sampled_on"), as_of) is None
            and nonnegative(row.get("value"))
            and (ceiling is None or row["value"] <= ceiling)
        ):
            accepted[analyte] = row

    refs = {
        code: str(accepted[name]["result_id"])
        for name, code in (("ec_dsm", "S3"), ("ph", "S4"), ("organic_matter_pct", "S7"))
        if name in accepted
    }
    parts = [accepted.get(name) for name in ("sand_pct", "silt_pct", "clay_pct")]
    # Use the same tolerance as the laboratory entry boundary.
    if (
        all(part and part.get("sample_id") for part in parts)
        and len({(part["sample_id"], part["sampled_on"]) for part in parts}) == 1
        and len({part["result_id"] for part in parts}) == 3
        and abs(sum(part["value"] for part in parts) - 100) <= 1
    ):
        refs["S8"] = ",".join(str(part["result_id"]) for part in parts)
    return refs


def _current_lab_ph(verdict, as_of: date) -> bool:
    """I4 is a monthly lab observation of each source, independent of EC clearance."""
    if (
        not isinstance(verdict.get("water_source_id"), str)
        or not verdict["water_source_id"].strip()
        or not isinstance(verdict.get("water_quality_sample_id"), str)
        or not verdict["water_quality_sample_id"].strip()
        or verdict.get("water_quality_tier") != "certified"
        or measurement(verdict.get("certified_lab_ph"), minimum=0, maximum=14) is None
    ):
        return False
    try:
        at = datetime.fromisoformat(verdict["sampled_at"])
        if at.tzinfo is None:
            return False
        sampled = at.astimezone(UTC).date()
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    # The binding reader already clips by instant. Only this UTC calendar month's
    # dated evidence counts for the monthly matrix, never an older salinity sample.
    return as_of.replace(day=1) <= sampled <= as_of


def field_observations(
    scope: DecisionScope,
    *,
    as_of: date,
    cultivar: str | None,
    sowing_date: date | None,
    area_ha: float | None,
    soil: dict,
    water: dict | None,
    phi_refs: tuple[str, ...],
    agronomist_stage_ref: str | None = None,
) -> FieldObservations:
    """Accept only owner-normalised units. Never infer varieties from crop names."""
    refs = {}
    if scope.season_id:
        if isinstance(cultivar, str) and cultivar.strip():
            refs["O1"] = scope.season_id
        if isinstance(sowing_date, date) and sowing_date <= as_of:
            refs["O2"] = scope.season_id
            if agronomist_stage_ref:
                refs["P1"] = agronomist_stage_ref
    if nonnegative(area_ha) and area_ha > 0:
        refs["O5"] = scope.material_digest
    refs.update(_soil_observations(scope, soil, as_of))
    if water:
        scope.check(water)
        for verdict in water.get("source_verdicts") or ():
            scope.check(verdict)
    verdicts = (water or {}).get("source_verdicts")
    if (
        verdicts
        and water.get("enforced") is True
        and all(
            v.get("status") == "clear"
            and v.get("water_quality_sample_id")
            and nonnegative(v.get("water_ec_ds_m"))
            for v in verdicts
        )
    ):
        refs["I3"] = ",".join(str(v["water_quality_sample_id"]) for v in verdicts)
    if (
        verdicts
        and water.get("enforced") is True
        and all(_current_lab_ph(v, as_of) for v in verdicts)
        and len({v["water_source_id"] for v in verdicts}) == len(verdicts)
        and len({v["water_quality_sample_id"] for v in verdicts}) == len(verdicts)
    ):
        refs["I4"] = ",".join(str(v["water_quality_sample_id"]) for v in verdicts)
    if phi_refs:
        refs["L3"] = ",".join(phi_refs)
    return FieldObservations(scope, tuple(sorted(refs.items())))
