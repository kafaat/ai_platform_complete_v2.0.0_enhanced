"""Suitability computations shared by soil, platform, introduction and offline gates.

Profiles, display labels and confidence remain with their owners. A zero-score
limit and a yield-decline onset have distinct types and cannot be substituted.
"""

from collections.abc import Mapping, Sequence

from shared.agronomy.crop_salinity import (
    POLICY_SPECS,
    Quantity,
    SalinityReading,
    SuitabilityPolicy,
    ZeroScoreLimit,
    ensure_same_quantity,
    policy_input_value,
    require_ece_method,
)
from shared.agronomy.numeric_validation import finite_number

_WEIGHTS = {"ph": 0.25, "salinity": 0.35, "rain": 0.20, "temp": 0.20}


def range_score(value: float, opt: tuple[float, float], ok: tuple[float, float]) -> float:
    """1.0 داخل النطاق الأمثل؛ يتناقص خطّيّاً إلى 0 عند حدّ المقبول؛ 0 خارجه."""
    value = finite_number(value, "factor")
    lo_opt, hi_opt = opt
    lo_ok, hi_ok = ok
    if lo_opt <= value <= hi_opt:
        return 1.0
    if value < lo_opt:
        if value <= lo_ok:
            return 0.0
        return (value - lo_ok) / (lo_opt - lo_ok)
    # value > hi_opt
    if value >= hi_ok:
        return 0.0
    return (hi_ok - value) / (hi_ok - hi_opt)


def soil_ece(value: float) -> SalinityReading:
    """Adapt an ECe-only service parameter, including callers outside HTTP."""
    return SalinityReading(finite_number(value, "ECe"), Quantity.SOIL_ECE)


def salinity_score(
    policy: SuitabilityPolicy, reading: SalinityReading, limit: ZeroScoreLimit
) -> float:
    """1.0 حتى نصف حدّ الدرجة الصفريّة الافتراضيّ، ثمّ ينخفض خطّيّاً إلى الصفر عند الحدّ."""
    if not isinstance(limit, ZeroScoreLimit):
        raise TypeError("a zero-score limit is required")
    if not POLICY_SPECS[policy].operational:
        raise ValueError("the reference yield policy cannot rank crops")
    value = policy_input_value(policy, reading)
    ensure_same_quantity(reading.quantity, limit.quantity, context=limit.crop)
    require_ece_method(limit.method)
    upper = limit.limit_ds_m
    full = upper * limit.full_score_fraction
    if value <= full:
        return 1.0
    if value >= upper:
        return 0.0
    # Preserve the last bit of the legacy weighted score, including near ties.
    if policy is SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED:
        return 1.0 - (value - full) / (upper - full)
    return (upper - value) / (upper - full)


def weighted_mean(components: Sequence[tuple[float, float]]) -> float:
    """Combine (score, weight) pairs before any display rounding."""
    total = 0.0
    value = 0.0
    for score, weight in components:
        score = finite_number(score, "score")
        weight = finite_number(weight, "weight")
        if not 0 <= score <= 1 or weight < 0:
            raise ValueError("invalid suitability component")
        total += weight
        value += score * weight
    return value / finite_number(total, "total weight") if total else 0.0


def aggregate_score(policy: SuitabilityPolicy, factors: Mapping[str, float]) -> float:
    """Combine observed factors according to the policy declared by each caller."""
    if policy is SuitabilityPolicy.SUITABILITY_SCORE_LIMITING_FACTOR:
        if not factors or not factors.keys() <= {"ph", "salinity", "texture"}:
            raise ValueError("expected at least one soil factor")
        values = [finite_number(v, k) for k, v in factors.items()]
        if any(not 0 <= v <= 1 for v in values):
            raise ValueError("invalid soil factor")
        return min(values)
    if policy is not SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED:
        raise ValueError("expected an operational suitability policy")
    if factors.keys() != _WEIGHTS.keys():
        raise ValueError("weighted scoring requires pH, salinity, rain and temperature factors")
    score = weighted_mean([(factors[name], weight) for name, weight in _WEIGHTS.items()])
    if factors["ph"] == 0.0 or factors["salinity"] == 0.0:
        return min(score, 0.35)
    return score
