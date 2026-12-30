"""Small immutable projection of the owner's water product, for display only."""

from dataclasses import dataclass
from datetime import datetime
from math import isclose, isfinite

from core.canonical_field_state import _digest
from core.season_phenology import resolve_crop_id


@dataclass(frozen=True)
class WaterAssessment:
    tenant: str
    field: str
    season: str
    crop_id: str
    state_digest: str
    depletion_mm: float
    taw_mm: float
    raw_fraction: float

    def summary(self, *, tenant_id, field_id, crop) -> dict:
        if (tenant_id, field_id, resolve_crop_id(crop)) != (self.tenant, self.field, self.crop_id):
            raise ValueError("water_assessment_scope_mismatch")
        return {
            "status": "observed",
            "available_fraction": round(
                available_water_fraction(self.depletion_mm, self.taw_mm), 6
            ),
            "threshold_reached": irrigation_due_by_soil(
                self.depletion_mm, self.taw_mm, self.raw_fraction
            ),
            "informational_only": True,
            "operational_allowed": False,
        }


def verified_water(
    state: dict, *, tenant_id, field_id, crop, now: datetime
) -> WaterAssessment | None:
    """Fail closed for a missing owner measurement, even if proposal eligibility is true."""
    water = state.get("water")
    season = state.get("season_id")
    if not isinstance(water, dict) or not season or not state.get("state_digest"):
        return None
    crop_id = resolve_crop_id(crop)
    if (
        not crop_id
        or water.get("schema_version") != "canonical_water_state.v1"
        or water.get("quality_status") != "verified"
        or water.get("operational_eligible") is not True
        or water.get("tenant_id") != tenant_id
        or water.get("field_id") != field_id
        or water.get("season_id") != season
        or not isinstance(water.get("crop"), str)
        or resolve_crop_id(water["crop"]) != crop_id
        or state.get("evidence_digests", {}).get("water") != _digest(water)
        or water.get("water_state_digest")
        != _digest(
            {
                k: v
                for k, v in water.items()
                if k not in {"water_state_digest", "forecast_window_end_utc"}
            }
        )
    ):
        return None
    try:
        expires = datetime.fromisoformat(water["forecast_window_end_utc"])
        if expires <= now or datetime.fromisoformat(state["as_of_time"]) > now:
            return None
    except (ValueError, TypeError, KeyError):
        return None
    values = [water.get(k) for k in ("depletion_mm", "taw_mm", "raw_fraction", "raw_mm")]
    if not all(type(x) in (float, int) and isfinite(x) for x in values):
        return None
    dr, taw, p, raw = values
    if not (0 <= dr <= taw and taw > 0 and 0 < p < 1 and 0 < raw < taw):
        return None
    # The owner stores depth and fraction rounded to four decimals.
    if not isclose(taw * p, raw, abs_tol=0.0001 + taw * 0.00005):
        return None
    return WaterAssessment(tenant_id, field_id, season, crop_id, state["state_digest"], dr, taw, p)


def available_water_fraction(depletion_mm: float, taw_mm: float) -> float:
    """جزء الماء المتاح المتبقّي في منطقة الجذور = 1 − Dr/TAW، مقصوص [0,1].

    1.0 = السعة الحقليّة (تربة ممتلئة)، 0.0 = نقطة الذبول (نفد المتاح). هذا هو
    **الأساس الفيزيائيّ للقرار الواعي بالتربة**: نفس ETc (⇒ نفس Dr) يستنزف الرمل
    (TAW منخفض) إلى كسر أدنى أسرع من الطين (TAW مرتفع) — فيُستحقّ الريّ في الرمل أوّلاً.
    """
    if taw_mm <= 0:
        return 0.0
    return max(0.0, min(1.0, 1.0 - depletion_mm / taw_mm))


def irrigation_due_by_soil(depletion_mm: float, taw_mm: float, raw_fraction: float) -> bool:
    """قرار توقيت الريّ الواعي بالتربة — يعتمد كسر الماء المتاح لا ETc وحده.

    مستحقّ حين ينزل الماء المتاح إلى عتبة الاستنفاد: AWF ≤ 1 − p (مكافئ Dr ≥ RAW).
    نفس Dr يستحقّ الريّ في الرمل (AWF أدنى) قبل الطين — فيزياء التربة تحكم التوقيت.
    """
    return available_water_fraction(depletion_mm, taw_mm) <= (1.0 - raw_fraction)
