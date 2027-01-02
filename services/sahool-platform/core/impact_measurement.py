"""core/impact_measurement.py — قياس الأثر المُحقَّق للقرارات المُنفَّذة (نقيّ، الشريحة 8).

المرحلة C. الحلقة (A) تُنفِّذ وتُسجِّل (execution_ledger)، و(B) تُحوكِم وتُمثِّل، لكن يبقى
السؤال الأهمّ بلا جواب مُجمَّع: **هل نفع؟** كم ماء وُفِّر فعلاً؟ ما نسبة نجاح التنفيذ؟ هذه
الوحدة تقيس الأثر المُحقَّق من سجلّ التنفيذ (لا تقدير، لا تنبّؤ — قياس ما حدث): تُجمِّع
نتائج القرارات (نُفِّذ/فشل) والماء الموفَّر (المطلوب − المُطبَّق) في ملخّص أثر صادق.

نقيّ وحتميّ (لا I/O): يأخذ سجلّات مُطبَّعة (المُنادي يقرؤها من execution_ledger +
dispatch_decisions معزولةً بـRLS)، يُرجِع `ImpactSummary`. صدق: الماء الموفَّر يُحسَب فقط
حين تتوفّر الكمّيّتان (المطلوبة والمُطبَّقة)؛ غيابهما ⇒ يُستثنى من حساب الماء (لا تلفيق).
يُغذّي الذكاء الاقتصاديّ (الشريحة 10) والتعلُّم المستمرّ (الشريحة 9).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from statistics import fmean, stdev
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.farm_costing import ActualCostLine, compute_profitability
from core.farm_operations_ledger import resolve_report_currency
from core.field_trial_design import MIN_REPLICATIONS
from core.season_comparison import SeasonMetrics, compare_seasons

# النتائج النهائيّة المعروفة (تطابق execution_ledger.outcome).
_EXECUTED = "executed"
_FAILED = "failed"


@dataclass
class ImpactRecord:
    """سجلّ أثر واحد مُطبَّع: نتيجة قرار + كمّيّات الماء (إن توفّرت)."""

    action_type: str
    outcome: str  # executed | failed
    water_requested_mm: float | None = None
    water_applied_mm: float | None = None


@dataclass
class ImpactSummary:
    """ملخّص الأثر المُحقَّق — قياس صادق لِما فعلته الحلقة فعلاً."""

    total_decisions: int = 0
    executed: int = 0
    failed: int = 0
    success_rate: float = 0.0  # executed / (executed+failed) — [0,1]
    water_requested_mm: float = 0.0
    water_applied_mm: float = 0.0
    # REQUESTED-MINUS-APPLIED-REPORTED-AS-WATER-SAVED-01: فرقُ المطلوب عن المُنفَّذ — **ليس وفراً**.
    # نقصُ التنفيذ قد يكون عطلاً أو انقطاعاً أو قراراً ميدانيّاً، ولا يُثبِت خفضَ سحبٍ مقيس ولا خفضَ
    # استهلاكٍ مائيّ ولا أثراً اقتصاديّاً؛ لكلٍّ منها دليلٌ مختلف (``SAVINGS_CLAIM``).
    requested_minus_applied_mm: float = 0.0
    water_records: int = 0  # عدد السجلّات التي أُحتسب لها الماء (شفافيّة التغطية)
    by_action: dict = field(
        default_factory=dict
    )  # {action_type: {executed, failed, requested_minus_applied_mm}}

    def to_dict(self) -> dict:
        return {**asdict(self), "savings_claim": dict(SAVINGS_CLAIM)}


# ما يلزم لكلّ ادّعاءٍ من أربعة لا يُغني أحدُها عن غيره. لا يُنتِج هذا الملخّصُ أيّاً منها.
SAVINGS_CLAIM: dict[str, Any] = {
    "status": "not_established",
    "basis": "requested_minus_applied",
    "not_a_saving_ar": "فرقُ المطلوب عن المُنفَّذ ليس وفراً: قد يكون نقصَ تنفيذ.",
    "evidence_required": {
        "withdrawal_reduction": "سحبٌ مقيسٌ بعدّاد مقابل خطّ أساسٍ أو مقارنةٍ مناسبة",
        "consumption_reduction": "خفضُ الاستهلاك المائيّ (ET) لا خفضُ الماء المُطبَّق وحده",
        "attribution": "مقارنةٌ مضبوطة بتكرارٍ كافٍ وضبطٍ للطقس والصنف والتربة",
        "economic_impact": "تكلفةٌ فعليّة وأثرٌ على الإنتاج — لا سعرُ الماء مضروباً في الفرق",
    },
}


def _to_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def measure_impact(records: list[ImpactRecord]) -> ImpactSummary:
    """يُجمِّع سجلّات الأثر في ملخّص مُحقَّق (نقيّ) — انظر docstring الوحدة.

    success_rate = نُفِّذ / (نُفِّذ + فشل) النهائيّة. فرقُ المطلوب عن المُطبَّق يُجمَع فقط من السجلّات
    التي توفّرت لها الكمّيّتان (المطلوبة ≥ المُطبَّقة)؛ يُحسَب per-action أيضاً. صدق: لا
    اختلاق أثر لسجلّ ناقص — يُحتسَب في النتائج لا في الماء.
    """
    summary = ImpactSummary(total_decisions=len(records))
    by_action: dict[str, dict] = {}

    for r in records:
        action = r.action_type or "unknown"
        slot = by_action.setdefault(
            action, {"executed": 0, "failed": 0, "requested_minus_applied_mm": 0.0}
        )
        outcome = (r.outcome or "").strip().lower()
        if outcome == _EXECUTED:
            summary.executed += 1
            slot["executed"] += 1
        elif outcome == _FAILED:
            summary.failed += 1
            slot["failed"] += 1

        req = _to_float(r.water_requested_mm)
        app = _to_float(r.water_applied_mm)
        # الفرق **مُوقَّع** لكلّ قرارٍ مُنفَّذ بكمّيّتين صالحتين (≥ 0): موجبٌ نقصُ تطبيق، وسالبٌ زيادةُ
        # تطبيق. كان الشرط req ≥ app فتُسقَط الزيادة من المجموع ومن water_records معاً — انحرافٌ
        # تنفيذيٌّ حقيقيٌّ يُعرَض صفراً (مراجعة Copilot على #1142).
        if outcome == _EXECUTED and req is not None and app is not None and req >= 0 and app >= 0:
            gap = req - app
            summary.water_requested_mm += req
            summary.water_applied_mm += app
            summary.requested_minus_applied_mm += gap
            summary.water_records += 1
            slot["requested_minus_applied_mm"] += gap

    finalized = summary.executed + summary.failed
    summary.success_rate = round(summary.executed / finalized, 3) if finalized else 0.0
    summary.water_requested_mm = round(summary.water_requested_mm, 2)
    summary.water_applied_mm = round(summary.water_applied_mm, 2)
    summary.requested_minus_applied_mm = round(summary.requested_minus_applied_mm, 2)
    for slot in by_action.values():
        slot["requested_minus_applied_mm"] = round(slot["requested_minus_applied_mm"], 2)
    summary.by_action = by_action
    return summary


# ────────────────────────────────────────────────────────────────────────────
# Descriptive matched field reports for a single intervention (DOK-10..14).
#
# Each observation covers a whole field and reporting period. Costs include the
# intervention once. Inputs are reported totals, not authenticated solely by
# naming a source. The caller must authorize all four field/season pairs and
# bind the current withdrawal to the workflow's meter evidence.
# ────────────────────────────────────────────────────────────────────────────

_Key = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
_Count = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
_Metrics = dict[str, float | None]


class ImpactObservation(BaseModel):
    """References identify period reports, not the physical devices used repeatedly."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    tenant_id: _Key
    field_id: _Key
    season_id: _Key
    period_id: _Key | None = None  # cross-field cycle when season IDs are field-specific
    crop_id: _Key
    soil_class: _Key
    irrigation_method: _Key
    observed_at: AwareDatetime
    area_ha: float = Field(strict=True, gt=0, allow_inf_nan=False)
    evidence_id: _Key
    yield_kg: _Count | None = None
    metered_m3: _Count | None = None
    meter_ref: _Key | None = None
    energy_kwh: _Count | None = None  # pumping electricity for this withdrawal only
    energy_ref: _Key | None = None
    # Whole-period person-hours and active ingredient mass (not formulation volume).
    # Omit absent additions from pre-upgrade command and evidence digests.
    labor_hours: _Count | None = Field(default=None, exclude_if=lambda v: v is None)
    labor_ref: _Key | None = Field(default=None, exclude_if=lambda v: v is None)
    pesticide_active_kg: _Count | None = Field(default=None, exclude_if=lambda v: v is None)
    pesticide_ref: _Key | None = Field(default=None, exclude_if=lambda v: v is None)
    # Explicit grid share of the reported pumping electricity; never assume all
    # pumping is grid-supplied (mixed solar/battery/grid farms are possible).
    grid_pumping_kwh: _Count | None = None
    revenue: _Count | None = None
    total_cost: _Count | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    grid_kg_co2e_per_kwh: _Count | None = None
    factor_ref: _Key | None = None

    @model_validator(mode="after")
    def check_sources(self) -> Self:
        if any(
            value.casefold() in {"unknown", "n/a", "غير معروف", "غير محدد"}
            for value in (self.crop_id, self.soil_class, self.irrigation_method)
        ):
            raise ValueError("known_matching_attributes_required")
        if all(
            value is None
            for value in (
                self.yield_kg,
                self.metered_m3,
                self.energy_kwh,
                self.labor_hours,
                self.pesticide_active_kg,
            )
        ) and (self.revenue is None or self.total_cost is None):
            raise ValueError("observation_without_measures")
        if (self.revenue is not None or self.total_cost is not None) and not self.currency:
            raise ValueError("report_currency_required")
        for value, reference in (
            (self.metered_m3, self.meter_ref),
            (self.energy_kwh, self.energy_ref),
            (self.labor_hours, self.labor_ref),
            (self.pesticide_active_kg, self.pesticide_ref),
            (self.grid_kg_co2e_per_kwh, self.factor_ref),
        ):
            if (value is None) != (reference is None):
                raise ValueError("measurement_reference_mismatch")
        if self.grid_pumping_kwh is not None and (
            self.energy_kwh is None or self.grid_pumping_kwh > self.energy_kwh
        ):
            raise ValueError("grid_pumping_share_exceeds_or_lacks_total")
        return self

    def period_references(self):
        return (
            self.evidence_id,
            self.meter_ref,
            self.energy_ref,
            self.labor_ref,
            self.pesticide_ref,
        )


class ImpactStudy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    baseline: ImpactObservation
    current: ImpactObservation
    control_baseline: ImpactObservation
    control: ImpactObservation


def _identity(value: str) -> str:
    """Canonical spelling for distinctness checks, even for compact UUIDs."""
    try:
        return str(UUID(value))
    except ValueError:
        return value.casefold()


def _validate_pairing(
    study: ImpactStudy,
    tenant_id: str,
    field_id: str,
    season_id: str,
    intervention_at: datetime,
    as_of: datetime,
) -> None:
    before, after = study.baseline, study.current
    previous, control = study.control_baseline, study.control
    if intervention_at.utcoffset() is None or as_of.utcoffset() is None:
        raise ValueError("aware_time_required")
    if (after.field_id, after.season_id) != (field_id, season_id):
        raise ValueError("intervention_scope_mismatch")
    if (
        before.field_id != field_id
        or previous.field_id != control.field_id
        or _identity(control.field_id) == _identity(field_id)
    ):
        raise ValueError("distinct_matched_fields_required")
    for left, right in ((before, after), (previous, control)):
        if not (left.observed_at < intervention_at < right.observed_at <= as_of):
            raise ValueError("observations_must_bracket_intervention")
        if _identity(left.season_id) == _identity(right.season_id) or _identity(
            left.period_id or left.season_id
        ) == _identity(right.period_id or right.season_id):
            raise ValueError("distinct_seasons_required")
    for left, right in ((before, previous), (after, control)):
        if (left.period_id or left.season_id) != (right.period_id or right.season_id):
            raise ValueError("matched_periods_required")

    for row in (before, after, previous, control):
        if row.tenant_id != tenant_id:
            raise ValueError("report_scope_mismatch")
        if (row.crop_id, row.soil_class, row.irrigation_method) != (
            after.crop_id,
            after.soil_class,
            after.irrigation_method,
        ):
            raise ValueError("matched_crop_soil_irrigation_required")
    validate_period_references(before, after, previous, control)


def validate_period_references(*rows: ImpactObservation) -> None:
    """Reject conflicting report identities before baseline lock and during replay."""
    seen: set[str] = set()
    factors: dict[str, float] = {}
    for row in rows:
        references = {_identity(v) for v in row.period_references() if v}
        if seen & references:
            raise ValueError("reused_observation")
        seen.update(references)
        if row.factor_ref and row.grid_kg_co2e_per_kwh is not None:
            factor = factors.setdefault(_identity(row.factor_ref), row.grid_kg_co2e_per_kwh)
            if factor != row.grid_kg_co2e_per_kwh:
                raise ValueError("inconsistent_emissions_factor")


def _checked(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("nonfinite_derived_metric")
    return value


def _ratio(value: float | None, divisor: float | None) -> float | None:
    return _checked(value / divisor) if value is not None and divisor else None


def _metrics(row: ImpactObservation) -> _Metrics:
    margin = None
    if row.revenue is not None and row.total_cost is not None and row.currency:
        cost = ActualCostLine(
            source_id=row.evidence_id,
            season_id=row.season_id,
            category="season_total",
            actual_cost=row.total_cost,
            currency=row.currency,
            source="extension_report",
        )
        margin = compute_profitability(
            row.season_id, revenue=row.revenue, cost_lines=[cost], currency=row.currency
        ).gross_margin
    emissions = None
    if row.grid_pumping_kwh is not None and row.grid_kg_co2e_per_kwh is not None:
        emissions = _checked(row.grid_pumping_kwh * row.grid_kg_co2e_per_kwh)
    return {
        "yield_kg_ha": _ratio(row.yield_kg, row.area_ha),
        "withdrawal_m3_ha": _ratio(row.metered_m3, row.area_ha),
        "pumping_kwh_ha": _ratio(row.energy_kwh, row.area_ha),
        "kg_per_m3": _ratio(row.yield_kg, row.metered_m3),
        "kg_per_kwh": _ratio(row.yield_kg, row.energy_kwh),
        "kwh_per_m3": _ratio(row.energy_kwh, row.metered_m3),
        "margin_per_ha": _ratio(margin, row.area_ha),
        "pumping_kg_co2e_ha": _ratio(emissions, row.area_ha),
    }


def _delta(after: _Metrics, before: _Metrics) -> _Metrics:
    return {
        key: _checked(a - b) if a is not None and (b := before[key]) is not None else None
        for key, a in after.items()
    }


def _yield_change(current: ImpactObservation, baseline: ImpactObservation) -> float | None:
    """Use the season comparator's zero-baseline convention; never impute a percentage."""

    def season(row: ImpactObservation) -> SeasonMetrics:
        value = _ratio(row.yield_kg, row.area_ha)
        return SeasonMetrics(row.season_id, row.crop_id, yield_t_ha=_ratio(value, 1000))

    summary = compare_seasons(season(current), season(baseline))
    pct = summary["metrics"].get("yield_t_ha", {}).get("percent_change")
    return _checked(pct) if pct is not None else None


def evaluate_impact(
    study: ImpactStudy,
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    intervention_at: datetime,
    as_of: datetime,
) -> dict:
    """Current minus baseline per field, then subtract the control's change.

    A single matched pair does not establish parallel trends or replication.
    The report cannot authorize promotion, certify savings or verify field data.
    """
    study = ImpactStudy.model_validate(study)
    _validate_pairing(study, tenant_id, field_id, season_id, intervention_at, as_of)
    rows = (study.baseline, study.current, study.control_baseline, study.control)
    currency = resolve_report_currency([row.currency for row in rows], None)
    metrics = list(map(_metrics, rows))
    # A missing arm suppresses the contrast. Don't retroactively change the
    # status or contents of earlier studies that never tracked these inputs.
    resources = {}
    for name in ("labor_hours", "pesticide_active_kg"):
        if any(getattr(row, name) is not None for row in rows):
            key = f"{name}_ha"
            for row, values in zip(rows, metrics, strict=True):
                values[key] = _ratio(getattr(row, name), row.area_ha)
            resources[key] = None
    baseline, current, previous, control = metrics
    change = _delta(current, baseline)
    control_change = _delta(control, previous)
    difference = _delta(change, control_change)
    for key in resources:
        # Positive means less use after accounting for the matched control's
        # trend. Negative values are increases, never clipped to zero.
        resources[key] = -difference[key] if difference[key] is not None else None
    return {
        "status": "partial" if None in difference.values() else "complete",
        "evidence_status": "reported",
        "currency": currency,
        "baseline": baseline,
        "current": current,
        "control_baseline": previous,
        "control": control,
        "change": change,
        "control_change": control_change,
        "difference_in_differences": difference,
        **({"reported_input_reductions": resources} if resources else {}),
        "yield_change_pct": _yield_change(study.current, study.baseline),
        "control_yield_change_pct": _yield_change(study.control, study.control_baseline),
        "emissions_scope": "estimated_grid_pumping_electricity_only",
        "causal_claim": False,
        "promotion_signal": False,
        "matched_pairs": 1,
        "trial_min_replications": MIN_REPLICATIONS,
        "savings_claim": {
            **SAVINGS_CLAIM,
            "basis": "matched_reported_withdrawals",
            "not_a_saving_ar": "تغيّر السحب في حقلين لا يثبت وفر الاستهلاك ولا سببه.",
        },
    }


def _attested_exposure(journal: dict, latest: dict) -> str | None:
    """The API rechecks consent and installation. Bind the review to this actual task."""
    registration = latest["register"]
    review = latest["review"]
    reviewer = review.get("actor")
    reference = review.get("exposure_ref")
    sensor = latest.get("sensor_coverage", {})
    task = latest.get("recommendation", {})
    response = latest.get("response", {})
    verification = latest.get("verification", {})
    if not (
        journal.get("exposure_current") is True
        and registration is journal["events"][0]
        and review.get("exposure_arm") == registration["trial_arm"]
        and isinstance(reference, str)
        and reference.strip()
        and reviewer
        and sensor.get("covered") is True
        and all(sensor.get(key) == journal[key] for key in ("tenant_id", "field_id", "season_id"))
        and 0 < sensor.get("revision", 0) < task.get("revision", 0)
        and task.get("task_id")
        and response.get("task_id") == verification.get("task_id") == task["task_id"]
        and response.get("decision") == "accepted"
        and verification.get("decision") == "observed"
    ):
        return None
    participants = [
        registration["farmer_id"],
        registration.get("agronomist_id"),
        verification.get("executor"),
    ]
    participants.extend(event.get("actor") for event in journal["events"] if event is not review)
    if any(not actor or _identity(actor) == _identity(reviewer) for actor in participants):
        return None
    return _identity(reference)


def _sensitivity(b: list[float], c: list[float]) -> dict:
    """Drop one matched pair at a time. These are sensitivity bounds, not confidence limits."""
    b_mean, c_mean = fmean(b), fmean(c)
    differences = [c_mean - fmean(b[:i] + b[i + 1 :]) for i in range(len(b))]
    differences.extend(fmean(c[:i] + c[i + 1 :]) - b_mean for i in range(len(c)))
    return {
        "B_sd": _checked(stdev(b)),
        "C_sd": _checked(stdev(c)),
        "C_minus_B_min": _checked(min(differences)),
        "C_minus_B_max": _checked(max(differences)),
    }


def _compare(assigned: list[tuple[dict, dict]], tenant_id: str) -> dict:
    arms = {"B": [], "C": []}
    summary = {
        "status": "blocked",
        "assignment": "declared",
        "exposure_status": "unverified",
        "sensitivity": {},
        "matched_pairs": {"B": 0, "C": 0},
        "min_replications": MIN_REPLICATIONS,
        "metrics": {},
        "currency": None,
        "causal_claim": False,
        "promotion_signal": False,
    }
    fields, farmers, strata, currencies = set(), set(), set(), set()
    periods = [[], []]
    reports = []
    for journal, latest in assigned:
        registration = latest["register"]
        arm = registration["trial_arm"]
        if arm not in arms:
            return {**summary, "reason": "invalid_arm"}
        impact = latest.get("impact")
        review = latest.get("review", {})
        if (
            not impact
            or journal.get("impact_evidence_current") is not True
            or review.get("verdict") != "reviewed"
            or review.get("impact_event_id") != impact["event_id"]
        ):
            # Never remove stale, disputed or unfinished members from a mean.
            return {**summary, "reason": "current_reviewed_pairs_required"}
        # Labels alone cannot prove that separate farms grew in the same season.
        if len(journal.get("calendar", ())) != 2:
            return {**summary, "reason": "season_calendar_required"}
        for group, interval in zip(periods, journal["calendar"], strict=True):
            group.append(interval)
            if max(x[0] for x in group) > min(x[1] for x in group):
                return {**summary, "reason": "non_overlapping_seasons"}
        baseline = latest["baseline"]
        study = ImpactStudy(
            baseline=baseline["baseline"],
            control_baseline=baseline["control_baseline"],
            current=impact["current"],
            control=impact["control"],
        )
        current = study.current
        rows = (study.baseline, current, study.control_baseline, study.control)
        if (
            current.field_id != journal["field_id"]
            or current.season_id != journal["season_id"]
            or any(row.tenant_id != tenant_id for row in rows)
        ):
            raise ValueError("cohort_scope_mismatch")
        pair = {_identity(current.field_id), _identity(study.control.field_id)}
        farmer = _identity(registration["farmer_id"])
        if len(pair) != 2 or fields & pair or farmer in farmers:
            return {**summary, "reason": "distinct_fields_and_farmers_required"}
        fields.update(pair)
        farmers.add(farmer)
        reports.extend(rows)
        strata.add(
            (
                current.crop_id,
                current.soil_class,
                current.irrigation_method,
                study.baseline.period_id or study.baseline.season_id,
                current.period_id or current.season_id,
            )
        )
        result = impact["result"]
        if result["currency"]:
            currencies.add(result["currency"])
        arms[arm].append(result["difference_in_differences"])
    if len(strata) > 1:
        return {**summary, "reason": "matched_periods_crop_soil_irrigation_required"}
    if len(currencies) > 1:
        return {**summary, "reason": "mixed_currencies"}
    try:
        validate_period_references(*reports)
    except ValueError as exc:
        return {**summary, "reason": str(exc)}
    summary["matched_pairs"] = {arm: len(pairs) for arm, pairs in arms.items()}
    if min(summary["matched_pairs"].values()) < MIN_REPLICATIONS:
        return {**summary, "reason": "insufficient_replication"}

    # A single unverified or recycled attestation withholds sensitivity for the whole group.
    refs = {_attested_exposure(journal, latest) for journal, latest in assigned}
    used = {
        _identity(ref)
        for report in reports
        for ref in (*report.period_references(), report.factor_ref)
        if ref
    }
    used.update(
        _identity(event[key])
        for journal, _ in assigned
        for event in journal["events"]
        for key in ("evidence_ref", "reported_evidence")
        if event.get(key)
    )
    attested = None not in refs and len(refs) == len(assigned) and refs.isdisjoint(used)
    if attested:
        summary["exposure_status"] = "attested"

    # Each pair contributes once, with equal weight. Missing measurements
    # suppress that endpoint across both arms, not just the affected field.
    metrics = {}
    for key in dict.fromkeys(key for pairs in arms.values() for pair in pairs for key in pair):
        if any(pair.get(key) is None for pairs in arms.values() for pair in pairs):
            metrics[key] = None
            if attested:
                summary["sensitivity"][key] = None
            continue
        b_values, c_values = ([pair[key] for pair in arms[arm]] for arm in ("B", "C"))
        b, c = _checked(fmean(b_values)), _checked(fmean(c_values))
        if attested:
            summary["sensitivity"][key] = _sensitivity(b_values, c_values)
        metrics[key] = {"B_minus_A": b, "C_minus_A": c, "C_minus_B": _checked(c - b)}
    return {
        **summary,
        "status": "descriptive" if all(metrics.values()) else "partial",
        "reason": None,
        "metrics": metrics,
        "currency": next(iter(currencies), None),
    }


def summarize_cohort(
    journals: list[dict], *, tenant_id: str, farm_id: str, group_id: str, role: str
) -> dict:
    """Report the lead network and reviewed pair contrasts without personal IDs."""
    if role != "owner" or not tenant_id or not farm_id or not group_id:
        raise ValueError("cohort_scope_mismatch")
    farmers, leaders, registrations = set(), set(), set()
    lead_fields, assigned = [], []
    accepted = observed = recommended = 0
    for journal in journals:
        events = journal["events"]
        if (
            journal["tenant_id"] != tenant_id
            or journal["farm_id"] != farm_id
            or not events
            or events[0]["kind"] != "register"
            or events[0]["farm_id"] != farm_id
            or events[0]["group_id"] != group_id
        ):
            raise ValueError("cohort_scope_mismatch")
        key = (_identity(journal["field_id"]), _identity(journal["season_id"]))
        if key in registrations:
            raise ValueError("duplicate_cohort_registration")
        registrations.add(key)
        latest = {event["kind"]: event for event in events}
        registration = events[0]
        farmer = _identity(registration["farmer_id"])
        farmers.add(farmer)
        if registration["lead_farmer"] is True:
            leaders.add(farmer)
            lead_fields.append({"field_id": journal["field_id"], "season_id": journal["season_id"]})
        if "recommendation" in latest:
            recommended += 1
            if latest.get("response", {}).get("decision") == "accepted":
                accepted += 1
                observed += latest.get("verification", {}).get("decision") == "observed"
        if registration.get("trial_arm") is not None:
            assigned.append((journal, latest))
    return {
        "group_id": group_id,
        "network": {
            "farmer_count": len(farmers),
            "lead_count": len(leaders),
            "member_count": len(farmers - leaders),
            "lead_fields": lead_fields,
            "registered_fields": len(registrations),
            "recommended_fields": recommended,
            "accepted_fields": accepted,
            "observed_fields": observed,
            "adoption_rate": observed / recommended if recommended else None,
        },
        "comparison": _compare(assigned, tenant_id),
    }
