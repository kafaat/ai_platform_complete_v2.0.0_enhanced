"""api/outcome_measurement.py — قياس نتائج القرار (Outcome Measurement)

#383: الطبقة التي تفرّق بين «نظام دعم قرار» و«نظام تشغيل». حتى الآن السلسلة:
رصد → تنبّؤ → قرار. هذه تضيف الخطوة التالية: **قياس النتيجة الفعليّة** للقرار:

  هل اتُّبِع الريّ الموصى به؟ ما فرق الميزانية عن الاستهلاك؟ هل وقع الإجهاد كما تُنبِّئ؟
  هل بلغ الإنتاج الهدف؟

نقيّة حتميّة (لا I/O). تقارن **المُخطَّط** (من القرار/الخطّة) بـ**المرصود** (قياس
ميدانيّ). صدق: تُقيِّم فقط ما توفّر طرفاه (مُخطَّط ومرصود)؛ الناقص يُعلَن «يحتاج بيانات»
لا يُفبرَك. فرق الميزانية أو التنفيذ ليس وفراً سببياً مثبتاً. هذه نصف حلقة التعلّم؛ «التعلّم» (تعديل المعايرة) طبقة لاحقة مستقلّة.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from shared.field_runtime_cohesion import derive_success, measure_outcome

# Historical measured execution comparison: read-only and no causal savings claim.
_SCENARIO_DIGEST = re.compile(r"^[0-9a-f]{64}$")


def _scenario_digest(body: dict) -> str:
    try:
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError, OverflowError):
        return ""
    return hashlib.sha256(raw.encode()).hexdigest()


def _scenario_number(value: Any, *, positive: bool = True) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        value = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(value) or (value <= 0 if positive else value < 0):
        return None
    return value


def _scenario_object(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _scenario_evidence(row: dict, arm: str) -> tuple[dict, float | None, list[str]]:
    applied = _scenario_object(row.get("as_applied"))
    verification = _scenario_object(row.get("verification"))
    reasons: list[str] = []
    if row.get("state") != "reconciled" or row.get("ledger_eligible") is not True:
        reasons.append(f"{arm}:RECONCILED_LEDGER_EVIDENCE_REQUIRED")
    if (
        row.get("execution_mode") != "manual_measured"
        or applied.get("quality") not in ("measured_meter", "measured_flow")
        or applied.get("ledger_eligible") is not True
        or applied.get("blocking_reasons")
    ):
        reasons.append(f"{arm}:MEASURED_WATER_EVIDENCE_REQUIRED")
    digest = row.get("as_applied_digest")
    body = {key: value for key, value in applied.items() if key != "as_applied_digest"}
    if (
        not isinstance(digest, str)
        or not _SCENARIO_DIGEST.fullmatch(digest)
        or applied.get("as_applied_digest") != digest
        or _scenario_digest(body) != digest
        or str(applied.get("execution_id")) != str(row.get("execution_id"))
    ):
        reasons.append(f"{arm}:AS_APPLIED_DIGEST_MISMATCH")
    verification_body = {
        key: verification.get(key)
        for key in (
            "execution_id",
            "as_applied_digest",
            "reviewer_id",
            "reviewed_at",
            "volume_verified",
            "timing_verified",
            "field_verified",
            "status",
            "blocking_reasons",
        )
    }
    # The verifier hashes datetime.isoformat() (+00:00); Pydantic's JSON mode
    # stores UTC as Z. Restore the original canonical representation.
    try:
        reviewed_at = datetime.fromisoformat(
            str(verification.get("reviewed_at")).replace("Z", "+00:00")
        )
        verified_at = datetime.fromisoformat(
            str(verification.get("verified_at")).replace("Z", "+00:00")
        )
        verification_time_valid = reviewed_at.utcoffset() is not None and reviewed_at == verified_at
        verification_body["reviewed_at"] = reviewed_at.isoformat()
    except ValueError:
        verification_time_valid = False
        verification_body["reviewed_at"] = None
    evidence = verification.get("evidence_digests")
    evidence_valid = (
        isinstance(evidence, list)
        and bool(evidence)
        and all(isinstance(item, str) and _SCENARIO_DIGEST.fullmatch(item) for item in evidence)
    )
    verification_body["evidence_digests"] = sorted(set(evidence)) if evidence_valid else []
    vd = row.get("verification_digest")
    if (
        verification.get("status") != "verified"
        or verification.get("ledger_eligible") is not True
        or verification.get("blocking_reasons") != []
        or str(verification.get("execution_id")) != str(row.get("execution_id"))
        or verification.get("as_applied_digest") != digest
        or not evidence_valid
        or not verification_time_valid
        or not verification.get("reviewer_id")
        or any(
            verification.get(key) is not True
            for key in ("volume_verified", "timing_verified", "field_verified")
        )
        or not isinstance(vd, str)
        or not _SCENARIO_DIGEST.fullmatch(vd)
        or verification.get("verification_digest") != vd
        or _scenario_digest(verification_body) != vd
    ):
        reasons.append(f"{arm}:VERIFICATION_BINDING_REQUIRED")
    depth = _scenario_number(row.get("target_depth_mm"))
    volume = _scenario_number(row.get("target_volume_m3"))
    area = volume / depth / 10 if depth is not None and volume is not None else None
    if area is None or not math.isfinite(area) or area <= 0:
        reasons.append(f"{arm}:POSITIVE_AREA_REQUIRED")
        area = None
    actual_volume = _scenario_number(applied.get("actual_volume_m3"))
    actual_depth = _scenario_number(applied.get("actual_depth_mm"))
    if actual_volume is None or actual_depth is None:
        reasons.append(f"{arm}:FINITE_POSITIVE_WATER_REQUIRED")
    elif area is not None:
        expected_volume = actual_depth * area * 10
        # Half the stored volume quantum (0.001 m³), plus half the depth
        # quantum (0.0001 mm) converted over this area. A fixed absolute
        # tolerance falsely rejects large fields; a relative tolerance grows
        # with the quantity instead of the actual rounding uncertainty.
        tolerance = 0.0005 + 0.0005 * area + math.ulp(actual_volume) + math.ulp(expected_volume)
        if not math.isclose(actual_volume, expected_volume, rel_tol=0.0, abs_tol=tolerance):
            reasons.append(f"{arm}:WATER_AREA_INCONSISTENT")
    return applied, area, reasons


def compare_irrigation_executions(baseline: dict, candidate: dict) -> dict:
    """Return null deltas unless both bound measured records are comparable."""
    left, left_area, reasons = _scenario_evidence(baseline, "baseline")
    right, right_area, right_reasons = _scenario_evidence(candidate, "candidate")
    reasons.extend(right_reasons)
    for key in ("field_id", "season_id", "system_id"):
        if not baseline.get(key) or not candidate.get(key) or baseline[key] != candidate[key]:
            reasons.append(f"SAME_{key.upper()}_REQUIRED")
    if str(baseline.get("execution_id")) == str(candidate.get("execution_id")):
        reasons.append("DISTINCT_EXECUTIONS_REQUIRED")
    if (
        left_area is not None
        and right_area is not None
        and not math.isclose(left_area, right_area, rel_tol=1e-6, abs_tol=1e-9)
    ):
        reasons.append("SAME_AREA_REQUIRED")
    usable = not reasons
    water = dict.fromkeys(
        (
            "baseline_volume_m3",
            "candidate_volume_m3",
            "baseline_minus_candidate_m3",
            "baseline_depth_mm",
            "candidate_depth_mm",
            "baseline_minus_candidate_mm",
        )
    )
    runtime = dict.fromkeys(("baseline_hours", "candidate_hours", "baseline_minus_candidate_hours"))
    if usable:
        for suffix, source in (("volume_m3", "actual_volume_m3"), ("depth_mm", "actual_depth_mm")):
            a, b = float(left[source]), float(right[source])
            water[f"baseline_{suffix}"] = a
            water[f"candidate_{suffix}"] = b
            water[
                f"baseline_minus_candidate_{suffix.removeprefix('volume_').removeprefix('depth_')}"
            ] = round(a - b, 4)
        a = _scenario_number(left.get("actual_runtime_h"))
        b = _scenario_number(right.get("actual_runtime_h"))
        if a is not None and b is not None:
            runtime.update(
                baseline_hours=a, candidate_hours=b, baseline_minus_candidate_hours=round(a - b, 4)
            )
        else:
            reasons.append("RUNTIME_MEASUREMENT_REQUIRED")
    explanations = {
        "RECONCILED_LEDGER_EVIDENCE_REQUIRED": "يلزم تنفيذ مُسوّى ومؤهل لدفتر المياه.",
        "MEASURED_WATER_EVIDENCE_REQUIRED": "يلزم قياس المياه؛ التقدير وحده لا يكفي.",
        "AS_APPLIED_DIGEST_MISMATCH": "بصمة قياس التنفيذ غير متطابقة.",
        "VERIFICATION_BINDING_REQUIRED": "التحقق المستقل غير مكتمل أو غير مربوط بالقياس.",
        "POSITIVE_AREA_REQUIRED": "مساحة التنفيذ الموجبة غير متاحة.",
        "FINITE_POSITIVE_WATER_REQUIRED": "كمية المياه أو عمقها غير صالح للمقارنة.",
        "WATER_AREA_INCONSISTENT": "الكمية والعمق لا يتفقان مع مساحة التنفيذ.",
        "SAME_FIELD_ID_REQUIRED": "يلزم الحقل نفسه للتنفيذين.",
        "SAME_SEASON_ID_REQUIRED": "يلزم الموسم نفسه للتنفيذين.",
        "SAME_SYSTEM_ID_REQUIRED": "يلزم نظام الري نفسه للتنفيذين.",
        "DISTINCT_EXECUTIONS_REQUIRED": "اختر تنفيذين مختلفين.",
        "SAME_AREA_REQUIRED": "مساحتا التنفيذ غير متطابقتين.",
        "RUNTIME_MEASUREMENT_REQUIRED": "زمن التشغيل المقيس غير متاح للتنفيذين.",
    }
    blockers_ar = [
        (
            "خط الأساس: "
            if reason.startswith("baseline:")
            else "التنفيذ المقارن: "
            if reason.startswith("candidate:")
            else ""
        )
        + explanations[reason.split(":")[-1]]
        for reason in reasons
    ]
    return {
        "status": "measured_comparison" if usable else "needs_data",
        "baseline_execution_id": str(baseline["execution_id"]),
        "candidate_execution_id": str(candidate["execution_id"]),
        "water": water,
        "runtime": runtime,
        "evidence": {
            arm: {
                "as_applied_digest": row["as_applied_digest"],
                "verification_digest": row["verification_digest"],
            }
            if usable
            else None
            for arm, row in (("baseline", baseline), ("candidate", candidate))
        },
        "causal_effect": {"status": "not_established"},
        "energy": {"status": "not_measured"},
        "economics": {"status": "not_computed"},
        "reasons": reasons,
        "warnings_ar": blockers_ar
        + [
            "مقارنة تاريخية وصفية بين تنفيذين؛ فرق المياه ليس وفراً سببياً مثبتاً.",
            "احتياج المحصول والطقس والتربة قد يختلف؛ لا توجد مقارنة مضبوطة أو قياسات أثر زراعي.",
            "الطاقة والتعرفة والتكاليف الكاملة غير مقيسة؛ زمن التشغيل لا يثبت توفير المال.",
        ],
    }


class OutcomeReplayScopeError(ValueError):
    """Storage receipt cannot be safely bound to the attempted operation."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


_PLANNED_METRIC_KEYS = {
    "irrigation": "recommended_irrigation_mm",
    "stress": "predicted_stress_days",
    "yield": "expected_yield_t_ha",
    "water_budget": "season_budget_mm",
}


def durable_outcome_measurement(planned, actual, sources, *, decision_id, field_id, region, linked):
    """Store the provenance and the idempotency scope with the measured report itself.

    Client labels remain useful for diagnostics, but a report whose comparison relies
    on an unverified label cannot enter settled-success or cumulative evidence counts.
    """
    metrics = measure_outcome(planned, actual)
    unverified = [
        item["key"]
        for item in metrics["metrics"]
        if item["status"] != "needs_data"
        and sources.get(_PLANNED_METRIC_KEYS.get(item["key"])) != "decision_record"
    ]
    if unverified:
        metrics["metrics"] = [
            {
                **item,
                "comparison_status": item["status"],
                "comparison_label_ar": item["label_ar"],
                "status": "needs_data",
                "label_ar": "مقارنة غير معتمدة: قيمة مخططة غير متحققة",
            }
            if item["status"] != "needs_data"
            else item
            for item in metrics["metrics"]
        ]
        metrics.update(n_evaluated=0, n_success=0, success_flags=[], data_completeness=0.0)
        metrics["warnings_ar"].append("التسمية المخططة غير متحققة؛ لا تُحتسب هذه العينة في التعلم")
    success = derive_success(metrics["metrics"])
    metrics["outcome_provenance"] = {
        "version": 1,
        "requested_decision_id": decision_id,
        "field_id": field_id,
        "region": region,
        "decision_link_status": "linked" if linked else "unlinked",
        "planned_sources": sources,
        "unverified_metrics": unverified,
        "settlement": "unverified"
        if unverified
        else "settled"
        if success is not None
        else "not_evaluated",
    }
    return metrics, success


def outcome_provenance_view(metrics):
    recorded = metrics.get("outcome_provenance") if isinstance(metrics, dict) else None
    if not isinstance(recorded, dict) or recorded.get("version") != 1:
        return {"planned_sources": None, "decision_link_status": "unavailable"}
    return {
        "planned_sources": recorded.get("planned_sources"),
        "decision_link_status": recorded.get("decision_link_status", "unavailable"),
    }


def _historical_parent_precedes_outcome(stored, canonical) -> bool:
    if (
        stored is None
        or not stored.get("field_id")
        or stored.get("field_id") != canonical.get("field_id")
    ):
        return False
    try:
        parent_at, outcome_at = stored.get("created_at"), canonical.get("created_at")
        parent_at = datetime.fromisoformat(parent_at) if isinstance(parent_at, str) else parent_at
        outcome_at = (
            datetime.fromisoformat(outcome_at) if isinstance(outcome_at, str) else outcome_at
        )
        return bool(
            parent_at
            and outcome_at
            and parent_at.tzinfo
            and outcome_at.tzinfo
            and parent_at <= outcome_at
        )
    except (TypeError, ValueError, AttributeError):
        return False


def require_same_outcome_scope(canonical, expected, stored=None) -> bool:
    """Return True only for a provably linked historical receipt without scope metadata."""
    metrics = canonical.get("metrics")
    recorded = metrics.get("outcome_provenance") if isinstance(metrics, dict) else None
    if recorded is None:
        if (
            expected["requested_decision_id"] is None
            or expected["decision_link_status"] != "linked"
        ):
            raise OutcomeReplayScopeError(503, "authoritative replay provenance unavailable")
        if (
            canonical.get("decision_id") != expected["requested_decision_id"]
            or canonical.get("field_id") != expected["field_id"]
            or canonical.get("region") != expected["region"]
        ):
            raise OutcomeReplayScopeError(409, "idempotency_key_in_use")
        if not _historical_parent_precedes_outcome(stored, canonical):
            raise OutcomeReplayScopeError(503, "authoritative replay provenance unavailable")
        return True
    if not isinstance(recorded, dict) or recorded.get("version") != 1:
        raise OutcomeReplayScopeError(503, "authoritative replay provenance unavailable")
    scope_keys = ("requested_decision_id", "field_id", "region", "decision_link_status")
    if not all(key in recorded for key in scope_keys):
        raise OutcomeReplayScopeError(503, "authoritative replay provenance unavailable")
    if (
        any(recorded[key] != expected[key] for key in scope_keys)
        or canonical.get("field_id") != recorded["field_id"]
        or canonical.get("region") != recorded["region"]
        or (
            recorded["requested_decision_id"] is not None
            and canonical.get("decision_id") != recorded["requested_decision_id"]
        )
    ):
        raise OutcomeReplayScopeError(409, "idempotency_key_in_use")
    return False


def historical_replay_view(canonical):
    """Retain the old outcome as historical evidence, never as a newly settled label."""
    raw_metrics = canonical.get("historical_metrics", canonical.get("metrics")) or {}
    return {
        **canonical,
        "historical_success": canonical.get("historical_success", canonical.get("success")),
        "historical_metrics": raw_metrics,
        "success": None,
        "metrics": {
            **measure_outcome({}, {}),
            "historical_provenance": "unavailable",
        },
        "planned_sources": None,
        "decision_link_status": "unavailable",
    }


def shape_outcome_row(row) -> dict:
    """يحوّل صفّ outcome_record إلى dict عرض — يفكّ JSONB ويُنسّق الوقت (نقيّ)."""

    def _loads(v):
        if v is None:
            return None
        return json.loads(v) if isinstance(v, str) else v

    created = row["created_at"]
    metrics = _loads(row["metrics"])
    return {
        "outcome_id": row["outcome_id"],
        "decision_id": row["decision_id"],
        "field_id": row["field_id"],
        "region": row["region"],
        "stage": row["stage"],
        "planned": _loads(row["planned"]),
        "actual": _loads(row["actual"]),
        "metrics": metrics,
        **outcome_provenance_view(metrics),
        "success": row["success"],
        "created_by": row["created_by"],
        "created_at": created.isoformat() if created is not None else None,
    }


def group_outcomes_by_decision(decision_ids, orows):
    """يجمع نتائج الحقل تحت قراراتها بمطابقة decision_id (نقيّ، لا قاعدة).

    يعيد (grouped, orphans): grouped قاموس {decision_id: [نتائج مُشكَّلة]}، وorphans
    قائمة النتائج التي لا قرار مُدام لها (decision_id خارج المُمرَّر) — تُكشَف لا تُخفى.
    """
    known = set(decision_ids)
    grouped: dict = {did: [] for did in known}
    orphans: list = []
    for r in orows:
        shaped = shape_outcome_row(r)
        did = shaped["decision_id"]
        if did in known:
            grouped[did].append(shaped)
        else:
            orphans.append(shaped)
    return grouped, orphans


def prepare_outcome_payload(payload, stored, planned, sources, requested_id):
    field_id = payload["field_id"] or (stored.get("field_id") if stored is not None else None)
    metrics, success = durable_outcome_measurement(
        planned,
        payload["actual"],
        sources,
        decision_id=payload["decision_id"] if requested_id else None,
        field_id=field_id,
        region=payload["region"],
        linked=stored is not None,
    )
    return {
        **payload,
        "field_id": field_id,
        "planned": planned,
        "metrics": metrics,
        "success": success,
    }
