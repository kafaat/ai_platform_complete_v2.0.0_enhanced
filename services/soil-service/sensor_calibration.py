"""Field calibration of a soil-moisture probe against oven-dry reference samples (SM-03).

Pure (no I/O). A reference sample is soil taken next to the probe at the probe's depth, dried at
105 degC to constant weight: gravimetric water content ``w`` (g/g). Volumetric content needs the
sample's dry bulk density: ``theta_v = w * rho_b / rho_w`` (rho_w = 1 g/cm3). Mixing the two units
is refused: a sample without bulk density is not usable.

The fit is ordinary least squares of theta_v (%) on the probe's value at sampling time, giving
``theta = slope * probe + intercept`` and its RMSE. The result is a *candidate*: the water balance
uses only a version a specialist approved (``status = 'approved'``), recorded as a new row so the
candidate and every earlier version stay as they were. A candidate is approved once (one approved
row, its id derived from the candidate's), and not by the person who built it.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

PRODUCT_TYPE = "soil_moisture_sensor_linear"
MIN_SAMPLES = 3
MAX_VALIDITY = timedelta(days=366)
BULK_DENSITY_RANGE = (0.8, 2.0)  # g/cm3, mineral soils
GRAVIMETRIC_RANGE = (0.0, 0.8)  # g/g


#: How the approver is known: by the name the calling service declares, not verified here.
# How ``built_by`` and ``approved_by`` were known: from the person's signed access token (ADR-0053),
# or only as the calling service declared them (development).
SIGNED_IDENTITY = "signed_access_token"
DECLARED_IDENTITY = "declared_unverified"


def approved_id(candidate_id: str) -> str:
    """One approved row per candidate: its id is derived from the candidate's (primary key)."""
    return f"{candidate_id}.approved"


class CalibrationRefused(ValueError):
    """The samples or the approval cannot make a usable calibration; ``code`` says why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _finite(value, code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationRefused(code)
    value = float(value)
    if not math.isfinite(value):
        raise CalibrationRefused(code)
    return value


def volumetric_pct(gravimetric_g_g, bulk_density_g_cm3) -> float:
    w = _finite(gravimetric_g_g, "sample_gravimetric_invalid")
    rho = _finite(bulk_density_g_cm3, "sample_bulk_density_required")
    if not GRAVIMETRIC_RANGE[0] <= w <= GRAVIMETRIC_RANGE[1]:
        raise CalibrationRefused("sample_gravimetric_out_of_range")
    if not BULK_DENSITY_RANGE[0] <= rho <= BULK_DENSITY_RANGE[1]:
        raise CalibrationRefused("sample_bulk_density_out_of_range")
    return w * rho * 100.0


def fit(samples: list[dict]) -> dict:
    """Least-squares line through (probe value, theta_v %) with its RMSE."""
    if not isinstance(samples, list) or len(samples) < MIN_SAMPLES:
        raise CalibrationRefused("reference_samples_insufficient")
    if not all(isinstance(s, dict) for s in samples):
        raise CalibrationRefused("sample_invalid")
    xs = [_finite(s.get("probe_value"), "sample_probe_value_invalid") for s in samples]
    ys = [volumetric_pct(s.get("gravimetric_g_g"), s.get("bulk_density_g_cm3")) for s in samples]
    n = len(xs)
    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        raise CalibrationRefused("probe_values_do_not_vary")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx
    intercept = mean_y - slope * mean_x
    rmse = math.sqrt(sum((slope * x + intercept - y) ** 2 for x, y in zip(xs, ys, strict=True)) / n)
    return {
        "slope": round(slope, 6),
        "intercept": round(intercept, 6),
        "rmse_vwc_pct": round(rmse, 4),
        "sample_count": n,
    }


def candidate(
    *,
    calibration_id: str,
    field_id: str,
    request: dict,
    now: datetime,
    identity: str = DECLARED_IDENTITY,
) -> dict:
    """The candidate record (status ``candidate``); nothing uses it until it is approved."""
    source_id = str(request.get("source_id") or "").strip()
    if not source_id:
        raise CalibrationRefused("probe_source_id_required")
    built_by = request.get("built_by")
    if not isinstance(built_by, str) or not built_by.strip():
        raise CalibrationRefused("builder_required")
    depth_from = _finite(request.get("depth_from_cm"), "depth_required")
    depth_to = _finite(request.get("depth_to_cm"), "depth_required")
    if not 0 <= depth_from < depth_to:
        raise CalibrationRefused("depth_invalid")
    line = fit(request.get("samples"))
    return {
        "calibration_id": calibration_id,
        "field_id": field_id,
        "product_type": PRODUCT_TYPE,
        "status": "candidate",
        "unit": "vwc_pct",
        "reference_method": "gravimetric_105C",
        "source_ids": [source_id],
        "depth_from_cm": depth_from,
        "depth_to_cm": depth_to,
        "samples": request["samples"],
        "built_by": built_by.strip(),
        "builder_identity": identity,
        "built_at": now.isoformat(),
        **line,
    }


def approved(
    candidate_payload: dict,
    *,
    approved_by: str,
    valid_from,
    valid_until,
    now,
    identity: str = DECLARED_IDENTITY,
) -> dict:
    """The approved version of a candidate: same coefficients, plus approver and validity.

    A signed approver is compared with a signed builder only: a name the builder merely declared
    could hide that both are one person.
    """
    if candidate_payload.get("status") != "candidate":
        raise CalibrationRefused("only_a_candidate_can_be_approved")
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise CalibrationRefused("approver_required")
    builder = str(candidate_payload.get("built_by") or "").strip()
    if not builder:
        raise CalibrationRefused("candidate_builder_unknown")
    if identity == SIGNED_IDENTITY and candidate_payload.get("builder_identity") != SIGNED_IDENTITY:
        raise CalibrationRefused("candidate_builder_unverified")
    if approved_by.strip().casefold() == builder.casefold():
        raise CalibrationRefused("approver_is_builder")
    try:
        start, end = datetime.fromisoformat(valid_from), datetime.fromisoformat(valid_until)
    except (TypeError, ValueError) as exc:
        raise CalibrationRefused("validity_invalid") from exc
    if start.tzinfo is None or end.tzinfo is None:
        raise CalibrationRefused("validity_needs_timezone")
    if not start < end or end - start > MAX_VALIDITY:
        raise CalibrationRefused("validity_invalid")
    return {
        **candidate_payload,
        "status": "approved",
        "candidate_id": candidate_payload["calibration_id"],
        "approved_by": approved_by.strip(),
        "approver_identity": identity,
        "approved_at": now.isoformat(),
        "valid_from": start.isoformat(),
        "valid_until": end.isoformat(),
    }
