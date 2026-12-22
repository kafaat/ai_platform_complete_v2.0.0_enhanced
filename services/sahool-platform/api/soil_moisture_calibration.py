"""Calibrated soil moisture → water balance (SM-01..SM-09).

Sensor soil moisture used to stop at the soil evidence store: the daily water balance (FAO-56)
carried depletion forward from the previous day and never read a sensor, so no calibration,
approved or not, could change an irrigation decision.

This module is pure (no I/O). It takes:

* a raw reading from ``soil_observations`` (v155; property ``soil_moisture``, volumetric %);
* the approved sensor calibrations stored in ``soil_regional_calibrations`` (v165) under
  ``product_type = 'soil_moisture_sensor_linear'``, payload::

      {"slope": a, "intercept": b,            # theta_corrected = a * theta_raw + b, vol %
       "unit": "vwc_pct",                     # volumetric; gravimetric is refused
       "rmse_vwc_pct": r,                     # against oven-dry reference samples
       "sample_count": n, "reference_method": "gravimetric_105C",
       "source_ids": [...], "depth_from_cm": d0, "depth_to_cm": d1,
       "valid_from": iso, "valid_until": iso, "approved_by": who}

* the canonical root-zone profile's weighted field capacity and wilting point.

and returns the corrected reading and the depletion it implies, with its uncertainty, or a stated
reason why no calibrated value exists. The raw reading is never replaced; nothing is adjusted
automatically: only a calibration a specialist approved is applied.
"""

from __future__ import annotations

import math
from datetime import datetime

PRODUCT_TYPE = "soil_moisture_sensor_linear"
APPROVED = "approved"
MIN_REFERENCE_SAMPLES = 3
# The gateway firmware's "soil_moisture_pct" is a two-point dry/wet index of the raw ADC
# (esp32_mesh_gateway.ino), not volumetric water content: the field calibration against oven-dry
# samples maps that index to theta, so its slope is often well below 1 (index 0-100 -> theta
# 5-40 % is about 0.35). Outside this range it is not a calibration of the same quantity.
SLOPE_RANGE = (0.1, 2.0)


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def calibration_problem(record: dict) -> str | None:
    """Why a stored calibration cannot be applied at all, or None when it is usable."""
    if record.get("product_type") != PRODUCT_TYPE:
        return "not_a_sensor_calibration"
    if record.get("status") != APPROVED:
        return "calibration_not_approved"
    payload = record.get("payload") or {}
    if payload.get("unit") != "vwc_pct":
        return "calibration_unit_not_volumetric"
    slope, intercept = _num(payload.get("slope")), _num(payload.get("intercept"))
    if slope is None or intercept is None:
        return "calibration_coefficients_missing"
    if not SLOPE_RANGE[0] <= slope <= SLOPE_RANGE[1]:
        return "calibration_slope_out_of_range"
    rmse = _num(payload.get("rmse_vwc_pct"))
    if rmse is None or rmse < 0:
        return "calibration_rmse_missing"
    count = payload.get("sample_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < MIN_REFERENCE_SAMPLES:
        return "calibration_reference_samples_insufficient"
    if not payload.get("approved_by"):
        return "calibration_approver_missing"
    if _when(payload.get("valid_from")) is None or _when(payload.get("valid_until")) is None:
        return "calibration_validity_missing"
    return None


def select_calibration(reading: dict, records: list[dict]) -> tuple[dict | None, str]:
    """The approved calibration that covers this reading (source, depth, time), or a reason.

    Among several that cover it, the one valid from the latest date wins, so a new approved
    version applies from its own date and an earlier reading keeps the version of its time.
    """
    observed = _when(reading.get("observed_at"))
    if observed is None:
        return None, "reading_time_unknown"
    covering = []
    reasons = set()
    for record in records:
        problem = calibration_problem(record)
        if problem:
            reasons.add(problem)
            continue
        payload = record["payload"]
        if reading.get("source_id") not in (payload.get("source_ids") or []):
            reasons.add("calibration_other_sensor")
            continue
        if _num(reading.get("depth_from_cm")) != _num(payload.get("depth_from_cm")) or _num(
            reading.get("depth_to_cm")
        ) != _num(payload.get("depth_to_cm")):
            reasons.add("calibration_other_depth")
            continue
        if not _when(payload["valid_from"]) <= observed <= _when(payload["valid_until"]):
            reasons.add("calibration_expired_or_not_yet_valid")
            continue
        covering.append(record)
    if not covering:
        if not records:
            return None, "no_calibration"
        # The most specific refusal: a covering record that lapsed beats one for another sensor.
        for reason in (
            "calibration_expired_or_not_yet_valid",
            "calibration_other_depth",
            "calibration_other_sensor",
        ):
            if reason in reasons:
                return None, reason
        return None, sorted(reasons)[0]
    best = max(covering, key=lambda r: _when(r["payload"]["valid_from"]))
    return best, "approved_calibration_applied"


def apply_calibration(raw_vwc_pct, record: dict) -> dict:
    """theta_corrected = slope * theta_raw + intercept, with the raw value kept beside it."""
    raw = _num(raw_vwc_pct)
    payload = record["payload"]
    if raw is None or not 0 <= raw <= 100:
        return {"available": False, "reason": "raw_reading_invalid", "raw_vwc_pct": raw}
    corrected = payload["slope"] * raw + payload["intercept"]
    if not 0 <= corrected <= 100:
        return {"available": False, "reason": "corrected_reading_out_of_range", "raw_vwc_pct": raw}
    return {
        "available": True,
        "raw_vwc_pct": raw,
        "corrected_vwc_pct": round(corrected, 3),
        "uncertainty_vwc_pct": float(payload["rmse_vwc_pct"]),
        "calibration_id": record.get("calibration_id"),
        "calibration_valid_from": str(payload["valid_from"]),
    }


def depletion_from_vwc(corrected_vwc_pct, *, field_capacity, wilting_point, taw_mm, rmse_vwc_pct):
    """Root-zone depletion implied by a corrected reading: Dr = TAW * (FC - theta) / (FC - WP).

    ``field_capacity`` and ``wilting_point`` are volumetric fractions (the canonical root-zone
    profile's weighted values). The point reading is taken as representative of the root zone,
    which is stated in the notes. Its uncertainty is the calibration RMSE carried through.
    """
    fc, wp, taw = _num(field_capacity), _num(wilting_point), _num(taw_mm)
    theta, rmse = _num(corrected_vwc_pct), _num(rmse_vwc_pct)
    if None in (fc, wp, taw, theta, rmse) or not 0 <= wp < fc <= 1 or taw <= 0:
        return {"available": False, "reason": "root_zone_hydraulics_unknown"}
    span = fc - wp
    raw_dr = taw * (fc - theta / 100.0) / span
    notes = ["sensor_point_taken_as_root_zone_mean"]
    if raw_dr < 0:
        notes.append("reading_above_field_capacity")
    if raw_dr > taw:
        notes.append("reading_below_wilting_point")
    return {
        "available": True,
        "depletion_mm": round(min(max(raw_dr, 0.0), taw), 2),
        "uncertainty_mm": round(taw * (rmse / 100.0) / span, 2),
        "notes": notes,
    }


#: Below this many mm the two estimates are taken to agree whatever the sensor's sigma.
DRIFT_FLOOR_MM = 5.0


def balance_disagreement(chain_mm, sensor_mm, sensor_uncertainty_mm) -> dict:
    """SM-08: does the carried balance disagree with the calibrated sensor beyond 2 sigma?

    A disagreement flags the probe (drift, salt, contact, displacement) or the balance (missed
    irrigation, rain) for a field check. It never changes the calibration: that needs new
    reference samples and a specialist's approval.
    """
    chain, sensor, sigma = _num(chain_mm), _num(sensor_mm), _num(sensor_uncertainty_mm)
    if chain is None or sensor is None or sigma is None:
        return {"compared": False}
    gap = round(chain - sensor, 2)
    limit = round(max(2.0 * sigma, DRIFT_FLOOR_MM), 2)
    return {"compared": True, "gap_mm": gap, "limit_mm": limit, "disagrees": abs(gap) > limit}


def irrigation_response(applied_mm, disagreement: dict) -> dict:
    """SM-07: after an irrigated day, did the calibrated probe see the water the balance booked?

    ``disagreement`` is :func:`balance_disagreement` of the balance's end-of-day depletion (which
    already subtracts the applied water) against the probe's reading the next morning. Within the
    limit the soil responded as expected. A probe drier than the balance by more than the limit
    means less water reached the root zone than was booked (runoff, a leak, a blocked emitter, deep
    percolation, or the probe); wetter means more than booked. Each is a named finding for a field
    check, not a correction of the balance or of the calibration.
    """
    applied = _num(applied_mm)
    if applied is None or applied <= 0 or not disagreement.get("compared"):
        return {"checked": False}
    gap = disagreement["gap_mm"]  # balance minus probe: negative = probe drier than booked
    if abs(gap) <= disagreement["limit_mm"]:
        verdict = "irrigation_response_as_expected"
    elif gap < 0:
        verdict = "irrigation_response_less_than_booked"
    else:
        verdict = "irrigation_response_more_than_booked"
    return {"checked": True, "applied_mm": applied, "gap_mm": gap, "verdict": verdict}


def calibrated_prior_depletion(
    reading: dict | None, records: list[dict], zone: dict
) -> tuple[float | None, dict]:
    """The prior day's depletion from a calibrated reading, or (None, why not).

    The water balance keeps its own chain whenever this returns None: a missing, unapproved,
    expired or out-of-scope calibration, a reading out of range, or a texture-fallback zone
    without measured field capacity and wilting point.
    """
    if reading is None:
        return None, {"used": False, "reason": "no_sensor_reading"}
    record, why = select_calibration(reading, records)
    if record is None:
        return None, {"used": False, "reason": why}
    corrected = apply_calibration(reading.get("value"), record)
    if not corrected["available"]:
        return None, {"used": False, "reason": corrected["reason"]}
    dr = depletion_from_vwc(
        corrected["corrected_vwc_pct"],
        field_capacity=zone.get("field_capacity"),
        wilting_point=zone.get("wilting_point"),
        taw_mm=zone.get("taw_mm"),
        rmse_vwc_pct=corrected["uncertainty_vwc_pct"],
    )
    if not dr["available"]:
        return None, {"used": False, "reason": dr["reason"]}
    return dr["depletion_mm"], {
        "used": True,
        "reason": why,
        "observation_id": reading.get("observation_id"),
        **corrected,
        "depletion_mm": dr["depletion_mm"],
        "uncertainty_mm": dr["uncertainty_mm"],
        "notes": dr["notes"],
    }


# ─── I/O for the water-balance worker (the only impure part) ────────────────────────────────

#: The newest sensor soil-moisture reading taken during the local day before the ledger date.
LATEST_SENSOR_READING_SQL = (
    "SELECT observation_id, source_id, (value_json #>> '{}')::numeric AS value, unit,"
    " depth_from_cm, depth_to_cm, observed_at"
    " FROM soil_observations"
    " WHERE tenant_id = $1::uuid AND field_id = $2 AND property = 'soil_moisture'"
    " AND source_type = 'sensor'"
    " AND observed_at >= (($3::date - 1)::timestamp AT TIME ZONE $4)"
    " AND observed_at < ($3::date::timestamp AT TIME ZONE $4)"
    " AND jsonb_typeof(value_json) = 'number'"
    " ORDER BY observed_at DESC LIMIT 1"
)

#: Approved sensor calibrations stored by the soil service for this field (v165).
SENSOR_CALIBRATIONS_SQL = (
    "SELECT calibration_id, product_type, status, payload FROM soil_regional_calibrations"
    " WHERE tenant_id = $1 AND field_id = $2 AND product_type = $3"
)


async def calibrated_sensor_prior(conn, *, tenant_id, field_id, ledger_date, ledger_tz, zone):
    """Read the reading and calibrations, then defer to :func:`calibrated_prior_depletion`."""
    import json

    reading = await conn.fetchrow(
        LATEST_SENSOR_READING_SQL, tenant_id, field_id, ledger_date, ledger_tz
    )
    if reading is None:
        return None, {"used": False, "reason": "no_sensor_reading"}
    rows = await conn.fetch(SENSOR_CALIBRATIONS_SQL, tenant_id, field_id, PRODUCT_TYPE)
    records = [
        {
            **dict(r),
            "payload": json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"],
        }
        for r in rows
    ]
    reading = dict(reading)
    reading["value"] = float(reading["value"]) if reading["value"] is not None else None
    for key in ("depth_from_cm", "depth_to_cm"):
        reading[key] = float(reading[key]) if reading[key] is not None else None
    for record in records:
        payload = record["payload"]
        for key in ("depth_from_cm", "depth_to_cm"):
            if isinstance(payload.get(key), (int, float)) and not isinstance(payload[key], bool):
                payload[key] = float(payload[key])
    return calibrated_prior_depletion(reading, records, zone)
