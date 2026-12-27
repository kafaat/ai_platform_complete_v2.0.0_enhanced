"""Conservative sowing-depth screening, not an operational prescription.

Depths are millimetres below the finished mineral-soil surface. The moisture
interval is an operator's assessment, not an inferred sensor measurement.
Never infer suitable moisture from texture, VWC alone, or a root-zone average.
"""

from __future__ import annotations

from collections.abc import Mapping

from shared.agronomy.numeric_validation import NumericInputError, finite_number

POLICY_VERSION = "sowing-depth-advisory.v1"
TEXTURES = frozenset({"sand", "loam", "silt", "clay", "unknown"})
RISKS = frozenset({"unknown", "clear", "adverse"})


def validate_establishment(block: object) -> list[str]:
    """Validate published reference intervals, not biological hard limits."""
    if not isinstance(block, Mapping):
        return ["establishment must be a mapping"]
    if set(block) - {"sowing_depth_mm", "source", "scope", "calibration_status"}:
        return ["establishment has unsupported fields"]
    interval = block.get("sowing_depth_mm")
    if not isinstance(interval, Mapping) or set(interval) != {"min", "max"}:
        return ["sowing_depth_mm requires min and max"]
    try:
        low = finite_number(interval["min"], "min")
        high = finite_number(interval["max"], "max")
        if not 0 <= low < high <= 300:
            return ["reference interval must satisfy 0 <= min < max <= 300 mm"]
    except NumericInputError as exc:
        return [str(exc)]
    if not all(isinstance(block.get(k), str) and block[k].strip() for k in ("source", "scope")):
        return ["reference source and applicable scope required"]
    if block.get("calibration_status") != "reference_only":
        return ["reference data cannot claim local calibration"]
    return []


def screen_depth(
    establishment: object,
    *,
    moisture_from_mm: float | None = None,
    moisture_to_mm: float | None = None,
    soil_texture: str = "unknown",
    seedbed_risk: str = "unknown",
) -> dict:
    """Intersect the reference band with explicitly assessed suitable moisture.

    No setpoint is emitted: even a nonempty intersection needs cultivar, local
    agronomy, independent measurements and machine acceptance. Texture is
    context, never a fixed depth multiplier. No invented probability/threshold.
    """
    out = {
        "policy_version": POLICY_VERSION,
        "operational_eligible": False,
        "supported": False,
        "status": "invalid_input",
        "recommended_depth_mm": None,
        "reference_range_mm": None,
        "candidate_range_mm": None,
        "source": None,
        "source_scope": None,
        "input_source": "manual_unverified",
        "message_ar": "مدخلات غير صالحة.",
    }
    if (
        not isinstance(soil_texture, str)
        or soil_texture not in TEXTURES
        or not isinstance(seedbed_risk, str)
        or seedbed_risk not in RISKS
    ):
        return out
    if (moisture_from_mm is None) != (moisture_to_mm is None):
        return out
    if moisture_from_mm is not None:
        try:
            a = finite_number(moisture_from_mm, "moisture_from_mm")
            b = finite_number(moisture_to_mm, "moisture_to_mm")
        except NumericInputError:
            return out
        if not 0 <= a < b <= 1000:
            return out
    if validate_establishment(establishment):
        return {**out, "status": "unsupported_reference", "message_ar": "لا يوجد نطاق مرجعي موثّق."}
    interval = establishment["sowing_depth_mm"]
    low, high = float(interval["min"]), float(interval["max"])
    out.update(
        supported=True,
        reference_range_mm={"min": low, "max": high},
        source=establishment["source"],
        source_scope=establishment["scope"],
    )
    if seedbed_risk == "adverse":
        return {
            **out,
            "status": "blocked",
            "message_ar": "توجد مخاطر في مهد البذرة؛ يلزم علاجها وتقييمها.",
        }
    if moisture_from_mm is None or seedbed_risk != "clear":
        return {
            **out,
            "status": "reference_only",
            "message_ar": "نطاق مرجعي فقط؛ يلزم تقييم الرطوبة والحرارة والملوحة والقشرة والانضغاط.",
        }
    start, end = max(low, a), min(high, b)
    if end - start < 1:  # a layer thinner than a millimetre is neither measured nor sown in
        return {
            **out,
            "status": "no_suitable_interval",
            "message_ar": "لا توجد طبقة رطبة مناسبة داخل النطاق المرجعي؛ راجع الري أو موعد الزراعة.",
        }
    return {
        **out,
        "status": "advisory_candidate",
        "candidate_range_mm": {"min": start, "max": end},
        "message_ar": "نطاق تقاطع استرشادي حسب تقييم يدوي غير متحقق؛ ليس عمق تشغيل أو وصفة.",
    }
