"""api/calibration_ingest.py — مسار التحقّق/الإدخال لقيم المعايرة الإقليميّة (#382).

عند توفّر قياسات ميدانيّة حقيقيّة لمنطقة يمنيّة، تمرّ هنا أوّلاً: نتحقّق من كلّ حقل
يقدّمه المستخدِم ضدّ حدود زراعيّة آمنة، نقبل ما هو ضمن المدى ونرفض ما خرج عنه بسبب
عربيّ صريح. لا نُلفّق أيّ قيمة ولا نَكتب إلى `_REGION_OVERRIDES` وقت التشغيل — نُرجِع
كتلة تجاوز نظيفة مُتحقَّقة (`override_block`) لينسخها فريق التشغيل بعد المراجعة.

`validate_region_calibration` نقيّ حتميّ (لا I/O). الأقسام التالية له تقرأ وتكتب عبر
اتّصال يمرّره المستدعي، وكانت وحدات مستقلّة قبل دمجها هنا (قرار المالك: لا وحدات جديدة):

  • مراجعة دليل الإجهاد — دفعة صريحة من نتائج الإجهاد المخزَّنة قبل تكييف RAW
    (كانت `api/calibration_evidence_review.py`).
  • تفعيل RAW الخبير — كسر RAW محفوظ لحقل وموسم ومرحلة واحدة
    (كانت `api/irrigation_calibration.py`).
  • تقييم معايرة توقّع الغلّة — مقابل عيّنة حجز لاحقة منفصلة المزارع
    (كانت `api/prediction_calibration_evaluation.py`).
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, date, datetime
from math import isfinite
from statistics import mean
from typing import Annotated, Literal
from uuid import UUID

from core.learning.prediction_calibration import (
    MIN_FARMS,
    MIN_PAIRS_FOR_SIGNAL,
    PredictionPair,
    analyze_systematic_bias,
    apply_calibration,
)
from core.outcome_reconciler import find_stored_value, recommendation_outcome_eligibility
from core.season_phenology import resolve_crop_id
from fastapi import HTTPException
from pydantic import BaseModel, Field

from api.calibration import normalize_region
from api.evidence_registry import evidence_from_persisted_outcomes
from api.field_context import _season_stage

# الحقل → (الحدّ الأدنى، الحدّ الأعلى، هل الأدنى مفتوح، هل الأعلى مفتوح).
# مفتوح = استبعاد الحدّ (strict)؛ مغلق = شموله.
_BOUNDS: dict[str, tuple[float, float, bool, bool]] = {
    "raw_fraction": (0.30, 0.70, False, False),
    "root_depth_m": (0.0, 3.0, True, False),  # (0, 3.0]
    "kc_dyn_min": (0.10, 0.50, False, False),
    "kc_dyn_max": (0.80, 1.50, False, False),
    "forecast_infiltration": (0.0, 1.0, False, False),
    "yield_uncertainty": (0.0, 1.0, False, False),
    "price_uncertainty": (0.0, 1.0, False, False),
}

_UPTAKE_KEYS = {"initial", "development", "mid", "late"}


def _check_bounds(field: str, value: float) -> str | None:
    """يُرجع سبب رفض عربيّاً إن خرجت القيمة عن المدى، وإلّا None."""
    lo, hi, lo_open, hi_open = _BOUNDS[field]
    lo_bad = value <= lo if lo_open else value < lo
    hi_bad = value >= hi if hi_open else value > hi
    if lo_bad or hi_bad:
        lo_br = "(" if lo_open else "["
        hi_br = ")" if hi_open else "]"
        return f"القيمة خارج المدى المسموح {lo_br}{lo}، {hi}{hi_br}"
    return None


def _validate_uptake(value: object) -> tuple[dict[str, float] | None, str | None]:
    """يتحقّق من نِسَب الامتصاص ككتلة واحدة. يُرجع (مقبول، سبب الرفض)."""
    if not isinstance(value, dict):
        return None, "يجب أن تكون نِسَب الامتصاص قاموساً"
    if set(value.keys()) != _UPTAKE_KEYS:
        return None, "مفاتيح نِسَب الامتصاص يجب أن تكون بالضبط {initial, development, mid, late}"
    for k, v in value.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return None, f"قيمة نِسبة الامتصاص لـ{k} يجب أن تكون رقماً"
        if not 0.0 <= v <= 1.0:
            return None, f"نِسبة الامتصاص لـ{k} خارج المدى [0، 1]"
    total = sum(float(v) for v in value.values())
    if abs(total - 1.0) > 0.01:
        return None, f"مجموع نِسَب الامتصاص يجب أن يساوي 1.0 ± 0.01 (الحاليّ {total})"
    return {k: float(v) for k, v in value.items()}, None


def validate_region_calibration(region: str, values: dict, source_ar: str | None = None) -> dict:
    """يتحقّق من قيم معايرة منطقة مقترَحة ضدّ حدود زراعيّة آمنة — نقيّ حتميّ.

    يفحص فقط الحقول التي يقدّمها المستدعي (كلّها اختياريّة). صدق: لا يُلفّق قيمة ولا
    يكتب إلى الحالة العامّة — يُرجِع `override_block` نظيفة لينسخها التشغيل يدويّاً.
    """
    key, _known = normalize_region(region)
    accepted: dict = {}
    rejected: list[dict] = []

    for field, value in values.items():
        if field == "uptake_fractions":
            ok, reason = _validate_uptake(value)
            if ok is not None:
                accepted[field] = ok
            else:
                rejected.append({"field": field, "value": None, "reason_ar": reason})
            continue
        if field not in _BOUNDS:
            rejected.append({"field": field, "value": value, "reason_ar": "حقل غير قابل للمعايرة"})
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value):
            rejected.append(
                {"field": field, "value": None, "reason_ar": "القيمة يجب أن تكون رقماً منتهياً"}
            )
            continue
        reason = _check_bounds(field, float(value))
        if reason is None:
            accepted[field] = float(value)
        else:
            rejected.append({"field": field, "value": value, "reason_ar": reason})

    # اتّساق Kc: إن قُبِل الحدّان معاً، يجب أن يكون الأدنى < الأعلى.
    if "kc_dyn_min" in accepted and "kc_dyn_max" in accepted:
        if not accepted["kc_dyn_min"] < accepted["kc_dyn_max"]:
            bad_min = accepted.pop("kc_dyn_min")
            bad_max = accepted.pop("kc_dyn_max")
            reason = "يجب أن يكون kc_dyn_min أصغر من kc_dyn_max"
            rejected.append({"field": "kc_dyn_min", "value": bad_min, "reason_ar": reason})
            rejected.append({"field": "kc_dyn_max", "value": bad_max, "reason_ar": reason})

    has_accepted = bool(accepted)
    validated = has_accepted and bool(source_ar and source_ar.strip())
    ready_to_persist = has_accepted and not rejected

    warnings_ar = [
        "لا يكتب القيم تلقائيّاً — انسخ override_block إلى _REGION_OVERRIDES بعد المراجعة",
    ]
    if not validated:
        if not has_accepted:
            warnings_ar.append("غير مُتحقَّق: لا حقول مقبولة (لا قيم ضمن المدى)")
        elif not (source_ar and source_ar.strip()):
            warnings_ar.append("غير مُتحقَّق: مصدر القياس (source_ar) مطلوب للتحقّق")
    if rejected and has_accepted:
        warnings_ar.append("بعض الحقول رُفِضت — راجِع rejected قبل الاعتماد")

    return {
        "region": key,
        "accepted": accepted,
        "rejected": rejected,
        "override_block": dict(accepted),
        "validated": validated,
        "source_ar": source_ar or None,
        "ready_to_persist": ready_to_persist,
        "calibrated": False,
        "warnings_ar": warnings_ar,
    }


# ── مراجعة دليل الإجهاد قبل تكييف RAW (كانت api/calibration_evidence_review.py) ──

EvidenceRef = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class EvidenceReviewRequest(BaseModel):
    observation_refs: dict[str, EvidenceRef] = Field(min_length=1, max_length=250)
    independent_observations_confirmed: bool
    valid_until: datetime


def evidence_digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _json_value(value):
    return json.loads(value) if isinstance(value, str) else value


async def read_stress_cohort(conn, tenant, region, refs):
    records = await conn.fetch(
        """SELECT o.outcome_id, o.decision_id, o.field_id, o.planned, o.actual, o.created_at, f.gov
           FROM outcome_record o
           JOIN fields f ON f.field_id=o.field_id AND f.tenant_id=o.tenant_id
           WHERE o.tenant_id=$1::uuid AND o.region=$2 AND o.outcome_id=ANY($3::varchar[])
           ORDER BY o.outcome_id FOR SHARE OF o""",
        tenant,
        region,
        sorted(refs),
    )
    if len(records) != len(refs):
        raise HTTPException(409, detail="review_outcomes_missing_or_out_of_scope")
    samples = []
    cohort = []
    decisions = set()
    fields = set()
    for row in records:
        if normalize_region(row["gov"])[0] != region:
            raise HTTPException(409, detail="review_field_region_mismatch")
        predicted = _json_value(row["planned"]).get("predicted_stress_days")
        observed = _json_value(row["actual"]).get("observed_stress_days")
        if type(predicted) is not int or type(observed) is not int or min(predicted, observed) < 0:
            raise HTTPException(422, detail="review_requires_paired_stress_days")
        if not row["decision_id"] or row["decision_id"] in decisions:
            raise HTTPException(422, detail="review_requires_distinct_decisions")
        decisions.add(row["decision_id"])
        fields.add(row["field_id"])
        stamp = row["created_at"].isoformat()
        cohort.append(
            {
                "outcome": row["outcome_id"],
                "decision": row["decision_id"],
                "field": row["field_id"],
                "predicted": predicted,
                "observed": observed,
                "created_at": stamp,
                "observation_ref": refs[row["outcome_id"]],
            }
        )
        samples.append(
            {
                "field_id": row["field_id"],
                "tenant_id": tenant,
                "created_at": stamp,
                "metrics": {
                    "n_evaluated": 1,
                    "n_success": int(observed <= predicted),
                    "success_flags": [],
                },
            }
        )
    evidence = evidence_from_persisted_outcomes(region, samples, reviewed=True)
    if len(fields) < 2 or evidence["evidence_level"] != "field_verified":
        raise HTTPException(422, detail="review_requires_complete_multifield_cohort")
    delta = sum(row["observed"] - row["predicted"] for row in cohort) / len(cohort)
    return evidence, delta, evidence_digest(cohort)


async def save_stress_review(conn, tenant, region, actor, req, baseline):
    refs = {key: ref.strip() for key, ref in req.observation_refs.items()}
    if (
        not req.independent_observations_confirmed
        or len(set(refs.values())) != len(refs)
        or req.valid_until.utcoffset() is None
        or req.valid_until <= datetime.now(UTC)
    ):
        raise HTTPException(422, detail="review_requires_independent_references_and_expiry")
    ev, delta, digest = await read_stress_cohort(conn, tenant, region, refs)
    review = {
        "observation_refs": refs,
        "cohort_digest": digest,
        "baseline_digest": evidence_digest(baseline),
        "valid_until": req.valid_until.isoformat(),
    }
    review_id = await conn.fetchval(
        """INSERT INTO calibration_audit (tenant_id, region, action, new_values, actor)
           VALUES ($1::uuid,$2,'stress_cohort_reviewed',$3::jsonb,$4)
           RETURNING audit_id""",
        tenant,
        region,
        json.dumps(review),
        actor,
    )
    return {
        "review_id": str(review_id),
        "cohort_digest": digest,
        "mean_stress_delta": delta,
        "evidence": ev,
    }


async def resolve_stress_review(conn, tenant, region, review_id: UUID, baseline):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"calibration-stress-review:{tenant}:{region}",
    )
    row = await conn.fetchrow(
        """SELECT new_values, actor FROM calibration_audit
           WHERE tenant_id=$1::uuid AND region=$2 AND audit_id=$3
             AND action='stress_cohort_reviewed'""",
        tenant,
        region,
        review_id,
    )
    if row is None:
        raise HTTPException(404, detail="stress_cohort_review_not_found")
    review = _json_value(row["new_values"])
    if datetime.fromisoformat(review["valid_until"]) <= datetime.now(UTC):
        raise HTTPException(409, detail="stress_cohort_review_expired")
    if review["baseline_digest"] != evidence_digest(baseline):
        raise HTTPException(409, detail="stress_cohort_baseline_changed")
    consumed = await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM calibration_audit
           WHERE tenant_id=$1::uuid AND region=$2 AND action='stress_cohort_consumed'
           AND (new_values->>'review_id'=$3 OR (new_values->'outcome_ids') ?| $4::text[]))""",
        tenant,
        region,
        str(review_id),
        sorted(review["observation_refs"]),
    )
    if consumed:
        raise HTTPException(409, detail="stress_cohort_review_consumed")
    ev, delta, digest = await read_stress_cohort(conn, tenant, region, review["observation_refs"])
    if digest != review["cohort_digest"]:
        raise HTTPException(409, detail="stress_cohort_changed")
    return (
        ev,
        delta,
        {
            "reviewed": True,
            "review_id": str(review_id),
            "cohort_digest": digest,
            "reviewed_by": row["actor"],
            "valid_until": review["valid_until"],
            "outcome_ids": sorted(review["observation_refs"]),
        },
    )


async def consume_stress_review(conn, tenant, region, actor, gate, decision_id, accepted):
    await conn.execute(
        """INSERT INTO calibration_audit (tenant_id, region, action, new_values, actor)
           VALUES ($1::uuid,$2,'stress_cohort_consumed',$3::jsonb,$4)""",
        tenant,
        region,
        json.dumps(
            {**gate, "decision_id": decision_id, "override_digest": evidence_digest(accepted)}
        ),
        actor,
    )


# ── تفعيل RAW الخبير لحقل وموسم ومرحلة (كانت api/irrigation_calibration.py) ──


class IrrigationCalibrationRequest(BaseModel):
    raw_fraction: float | None = Field(default=None, ge=0.30, le=0.70, allow_inf_nan=False)
    valid_until: datetime | None = None
    review_id: UUID | None = None
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=512)
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    action: Literal["activate", "revoke"]


async def irrigation_calibration_scope(conn, tenant_id, field_id, season, crop, stage):
    if not season or not crop or not stage:
        return None
    row = await conn.fetchrow(
        """SELECT f.gov, s.crops, s.sowing_date, s.cultivar
           FROM fields f
           JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id AND s.status='active'
           WHERE f.tenant_id=$1::uuid AND f.field_id=$2 AND s.season_id=$3""",
        tenant_id,
        field_id,
        str(season["season_id"]),
    )
    region, known = normalize_region(row["gov"] if row else None)
    if not known:
        return None
    crops = row["crops"]
    if isinstance(crops, str):
        crops = json.loads(crops)
    crop_id = resolve_crop_id(crop)
    sowing = row["sowing_date"]
    if (
        not crop_id
        or not isinstance(crops, list)
        or len(crops) != 1
        or resolve_crop_id(crops[0]) != crop_id
        or sowing is None
        or _season_stage(crop, (date.today() - sowing).days) != stage
    ):
        return None
    return {
        "field_id": field_id,
        "season_id": str(season["season_id"]),
        "crop": crop_id,
        "cultivar": row["cultivar"],
        "stage": stage,
        "region": region,
    }


_LATEST_SQL = """
SELECT audit_id, action, new_values, actor
FROM calibration_audit
WHERE tenant_id=$1::uuid AND region=$2
  AND action IN ('irrigation_raw_activated', 'irrigation_raw_revoked')
  AND new_values->>'field_id'=$3 AND new_values @> $4::jsonb
ORDER BY created_at DESC, audit_id DESC LIMIT 1
"""


async def resolve_irrigation_calibration(conn, tenant_id, scope, *, now):
    if scope is None:
        return None
    row = await conn.fetchrow(
        _LATEST_SQL, tenant_id, scope["region"], scope["field_id"], json.dumps(scope)
    )
    if not row or row["action"] != "irrigation_raw_activated":
        return None
    values = row["new_values"]
    if isinstance(values, str):
        values = json.loads(values)
    if datetime.fromisoformat(values["valid_until"]) <= now:
        return None
    return {**values, "version": str(row["audit_id"]), "approved_by": row["actor"]}


async def record_irrigation_calibration(conn, tenant_id, actor, scope, req, *, now=None):
    if scope is None:
        raise HTTPException(409, detail="irrigation_calibration_scope_unavailable")
    now = now or datetime.now(UTC)
    reference = (req.evidence_ref or "").strip()
    if req.review_id is None:
        if not reference or not req.evidence_sha256:
            raise HTTPException(422, detail="calibration_evidence_reference_required")
    elif (
        req.action != "activate" or reference or req.evidence_sha256 or req.raw_fraction is not None
    ):
        raise HTTPException(422, detail="calibration_review_activation_requires_review_only")
    values = {**scope, "evidence_ref": reference, "evidence_sha256": req.evidence_sha256}
    # Serialize activation and revocation inside this field's scope.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"irrigation-calibration:{tenant_id}:{scope['field_id']}",
    )
    if req.action == "activate":
        if req.valid_until is None or req.valid_until.utcoffset() is None or req.valid_until <= now:
            raise HTTPException(422, detail="calibration_validity_required")
        saved = await conn.fetchrow(
            """SELECT override_values, source_ar FROM calibration_override
               WHERE tenant_id=$1::uuid AND region=$2 AND validated FOR SHARE""",
            tenant_id,
            scope["region"],
        )
        draft = saved["override_values"] if saved else {}
        if isinstance(draft, str):
            draft = json.loads(draft)
        fraction = req.raw_fraction
        if req.review_id is not None:
            receipt = await conn.fetchval(
                """SELECT new_values FROM calibration_audit
                   WHERE tenant_id=$1::uuid AND region=$2 AND action='stress_cohort_consumed'
                     AND new_values->>'review_id'=$3""",
                tenant_id,
                scope["region"],
                str(req.review_id),
            )
            if isinstance(receipt, str):
                receipt = json.loads(receipt)
            if not receipt or receipt.get("override_digest") != evidence_digest(draft):
                raise HTTPException(409, detail="calibration_review_draft_mismatch")
            review_until = datetime.fromisoformat(receipt["valid_until"])
            if req.valid_until > review_until:
                raise HTTPException(409, detail="calibration_activation_exceeds_review_validity")
            fraction = draft.get("raw_fraction")
            values.update(
                review_id=str(req.review_id),
                evidence_ref=str(req.review_id),
                evidence_sha256=receipt["cohort_digest"],
                adaptation_decision_id=receipt["decision_id"],
            )
        verdict = validate_region_calibration(
            scope["region"],
            {"raw_fraction": draft.get("raw_fraction")},
            source_ar=saved["source_ar"] if saved else None,
        )
        if not verdict["validated"] or verdict["accepted"].get("raw_fraction") != fraction:
            raise HTTPException(409, detail="calibration_saved_value_changed")
        values.update(raw_fraction=fraction, valid_until=req.valid_until.isoformat())
        action = "irrigation_raw_activated"
    else:
        action = "irrigation_raw_revoked"
    latest = await conn.fetchrow(
        _LATEST_SQL, tenant_id, scope["region"], scope["field_id"], json.dumps(scope)
    )
    if latest and latest["action"] == action:
        previous = latest["new_values"]
        if isinstance(previous, str):
            previous = json.loads(previous)
        if previous == values:
            return {"version": str(latest["audit_id"]), "action": req.action, **values}
    version = await conn.fetchval(
        """INSERT INTO calibration_audit
           (tenant_id, region, action, new_values, source_ar, actor, created_at)
           VALUES ($1::uuid,$2,$3,$4::jsonb,$5,$6,clock_timestamp()) RETURNING audit_id""",
        tenant_id,
        scope["region"],
        action,
        json.dumps(values),
        values["evidence_ref"],
        actor,
    )
    return {"version": str(version), "action": req.action, **values}


# ── تقييم معايرة توقّع الغلّة على حجز منفصل المزارع (كانت api/prediction_calibration_evaluation.py) ──

SCOPED_YIELD_ROWS_SQL = """
SELECT ro.outcome_id, ro.field_id, ro.season_id, ro.farm_id, ro.crop,
       ro.predicted_yield_t_ha, ro.actual_yield_t_ha, ro.matured_within_lag,
       ro.outcome_recorded_at, r.issued_at, r.recommendation
FROM recommendation_outcomes ro
JOIN recommendations r ON r.tenant_id=ro.tenant_id AND r.rec_id=ro.recommendation_id
  AND r.field_id=ro.field_id AND r.farm_id=ro.farm_id AND r.crop=ro.crop
JOIN fields f ON f.field_id=ro.field_id AND f.tenant_id=ro.tenant_id
JOIN seasons s ON s.tenant_id=ro.tenant_id AND s.field_id=ro.field_id AND s.season_id=ro.season_id
WHERE ro.tenant_id=$1::uuid AND ro.crop=$2
  AND r.provenance->'yield_prediction_context' = $3::jsonb
  AND s.cultivar IS NOT DISTINCT FROM $4::text
  AND ro.outcome_recorded_at <= $5
  AND NOT EXISTS (
      SELECT 1 FROM recommendations duplicate
      WHERE duplicate.tenant_id=r.tenant_id AND duplicate.rec_id=r.rec_id
        AND duplicate.id<>r.id
  )
ORDER BY r.issued_at, ro.outcome_id
"""


def evaluate_prediction_candidate(rows, *, scope: dict, cutoff: datetime) -> dict:
    fit = []
    prospective = []
    used_units = set()
    for record in rows:
        row = dict(record)
        verdict = recommendation_outcome_eligibility(row, require_acceptance=False)
        issued, recorded = row["issued_at"], row["outcome_recorded_at"]
        if not verdict["eligible"] or not issued or not recorded or recorded <= issued:
            continue
        if not all(row.get(key) for key in ("farm_id", "field_id", "season_id")):
            continue
        unit = (row["field_id"], row["season_id"])
        if unit in used_units:
            continue
        predicted, actual = float(row["predicted_yield_t_ha"]), float(row["actual_yield_t_ha"])
        stored = find_stored_value(row["recommendation"], "predicted_yield_t_ha")
        # Compare against the sealed prediction at the outcome column's numeric(8,3) precision.
        if (
            type(stored) not in (int, float)
            or not math.isfinite(stored)
            or abs(predicted - stored) > 0.0005000001
            or predicted < 0
            or actual <= 0
        ):
            continue
        if recorded < cutoff:
            partition = fit
        elif issued >= cutoff:
            partition = prospective
        else:
            continue
        used_units.add(unit)
        pair = PredictionPair(predicted, actual, scope["crop_id"], row["farm_id"])
        partition.append((str(row["outcome_id"]), pair, issued.isoformat(), recorded.isoformat()))

    fit_farms = {pair.farm_id for _, pair, _, _ in fit}
    holdout = [entry for entry in prospective if entry[1].farm_id not in fit_farms]
    holdout_farms = {pair.farm_id for _, pair, _, _ in holdout}
    result = {
        "scope": scope,
        "cutoff": cutoff.isoformat(),
        "fit_pairs": len(fit),
        "fit_farms": len(fit_farms),
        "holdout_pairs": len(holdout),
        "holdout_farms": len(holdout_farms),
        "holdout_excluded_fit_farm": len(prospective) - len(holdout),
        "applied": False,
        "eligible_for_review": False,
        "status": "insufficient_independent_evidence",
    }
    if (
        len(fit) < MIN_PAIRS_FOR_SIGNAL
        or len(fit_farms) < MIN_FARMS
        or len(holdout) < MIN_PAIRS_FOR_SIGNAL
        or len(holdout_farms) < MIN_FARMS
    ):
        return result

    fitted = analyze_systematic_bias([pair for _, pair, _, _ in fit])
    if not fitted["can_calibrate"] or fitted["correction_factor"] == 1.0:
        return {**result, "status": "no_fit_signal"}

    before = mean(abs(pair.predicted - pair.actual) for _, pair, _, _ in holdout)
    after = mean(
        abs(apply_calibration(pair.predicted, fitted)["calibrated_prediction"] - pair.actual)
        for _, pair, _, _ in holdout
    )
    manifest = [
        [identity, pair.farm_id, pair.predicted, pair.actual, issued, recorded]
        for identity, pair, issued, recorded in (*fit, *holdout)
    ]
    improved = round(after, 6) < round(before, 6)
    return {
        **result,
        "eligible_for_review": improved,
        "status": "review_candidate" if improved else "holdout_not_improved",
        "candidate_correction_factor": fitted["correction_factor"],
        "holdout_mae_before_t_ha": round(before, 6),
        "holdout_mae_after_t_ha": round(after, 6),
        "evidence_sha256": evidence_digest(
            [scope, cutoff.isoformat(), fitted["correction_factor"], manifest]
        ),
    }
