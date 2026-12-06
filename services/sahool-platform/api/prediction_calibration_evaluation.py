"""Evaluate recorded yield predictions against a later, farm-disjoint holdout."""

from __future__ import annotations

import math
from datetime import datetime
from statistics import mean

from core.learning.prediction_calibration import (
    MIN_FARMS,
    MIN_PAIRS_FOR_SIGNAL,
    PredictionPair,
    analyze_systematic_bias,
    apply_calibration,
)
from core.outcome_reconciler import find_stored_value, recommendation_outcome_eligibility

from api.calibration_evidence_review import evidence_digest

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
