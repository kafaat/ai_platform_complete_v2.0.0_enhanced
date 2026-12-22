"""WAT-11: the authorized writer of observed irrigation water quality.

Until this module, no production path wrote ``irrigation_water_quality_samples``: the source
binding reader (``irrigation_source_binding.ACTIVE_BINDINGS_SQL``) and the salinity gate read
samples that only fixtures created, and v312's sodium, calcium and magnesium columns had no
writer at all (#1918: "the canonical measurement-to-source writer remains unproven").

What this writer guarantees:

* The sample is tied to a water source of the caller's tenant, by its canonical id. A source
  the tenant cannot see is 404 (RLS), never a guessed bridge.
* Observed values only. A value the request does not carry stays NULL (unknown); nothing is
  derived from EC or SAR, and an observed zero stays zero.
* A decision-grade sample (``field_validated`` or ``certified``, the labels the salinity gate
  accepts, ``canonical_well_capability.DECISION_GRADE_SAMPLE_QUALITIES``) changes irrigation
  decisions, so it needs a named laboratory and a report reference, and the caller must also
  hold ``DECISION_APPROVE``. ``estimated`` and ``measured`` samples are recorded but never
  reach a decision.
* A reported SAR that contradicts the reported ions is refused, since one of them is wrong:
  SAR = Na / sqrt((Ca + Mg) / 2), all in meq/L.
* Append-only: a correction is a new sample. The reader takes the latest eligible sample.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

DECISION_GRADE_QUALITIES = frozenset({"field_validated", "certified"})
SAMPLED_AT_SKEW = timedelta(minutes=5)
#: SAR from a laboratory is rounded; a difference above both bounds is a contradiction.
SAR_ABSOLUTE_TOLERANCE = Decimal("0.1")
SAR_RELATIVE_TOLERANCE = Decimal("0.05")

OBSERVATIONS = (
    "ec_ds_m",
    "ph",
    "sar",
    "chloride_mg_l",
    "boron_mg_l",
    "sodium_meq_l",
    "calcium_meq_l",
    "magnesium_meq_l",
)
IONS = ("sodium_meq_l", "calcium_meq_l", "magnesium_meq_l")


def _value() -> Any:
    return Field(None, ge=0, allow_inf_nan=False, max_digits=12, decimal_places=6)


class WaterQualitySampleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sampled_at: AwareDatetime
    quality: Literal["estimated", "measured", "field_validated", "certified"] = "measured"
    ec_ds_m: Decimal | None = _value()
    ph: Decimal | None = Field(None, ge=0, le=14, allow_inf_nan=False)
    sar: Decimal | None = _value()
    chloride_mg_l: Decimal | None = _value()
    boron_mg_l: Decimal | None = _value()
    sodium_meq_l: Decimal | None = _value()
    calcium_meq_l: Decimal | None = _value()
    magnesium_meq_l: Decimal | None = _value()
    laboratory: str | None = Field(None, min_length=1, max_length=200)
    report_ref: str | None = Field(None, min_length=1, max_length=200)


def sar_from_ions(sodium: Decimal, calcium: Decimal, magnesium: Decimal) -> Decimal | None:
    """Sodium adsorption ratio from meq/L concentrations; None when Ca + Mg is zero."""
    divalent = calcium + magnesium
    if divalent <= 0:
        return None
    return sodium / (divalent / 2).sqrt()


def sample_problem(req: WaterQualitySampleRequest, now: datetime) -> str | None:
    """The reason the sample cannot be recorded, or None."""
    if all(getattr(req, name) is None for name in OBSERVATIONS):
        return "water_quality_no_observation"
    if req.sampled_at > now + SAMPLED_AT_SKEW:
        return "water_quality_sampled_in_future"
    if req.quality in DECISION_GRADE_QUALITIES and not (req.laboratory and req.report_ref):
        return "water_quality_decision_grade_needs_laboratory_report"
    ions = [getattr(req, name) for name in IONS]
    if req.sar is not None and all(v is not None for v in ions):
        computed = sar_from_ions(*ions)
        if computed is None:
            return "water_quality_sar_undefined_for_ions"
        tolerance = max(SAR_ABSOLUTE_TOLERANCE, SAR_RELATIVE_TOLERANCE * computed)
        if abs(req.sar - computed) > tolerance:
            return "water_quality_sar_contradicts_ions"
    return None


SOURCE_VISIBLE_SQL = "SELECT 1 FROM irrigation_water_sources WHERE id = $1::uuid"


def insert_sql(columns: list[str]) -> str:
    """The INSERT for the observed columns only, so a missing ion column (v312 not yet
    applied) refuses only a sample that carries ions."""
    names = ["tenant_id", "water_source_id", "sampled_at", "quality", "laboratory", "evidence"]
    names += columns
    params = ", ".join(
        ["$1::uuid", "$2::uuid", "$3", "$4", "$5", "$6::jsonb"]
        + [f"${i}" for i in range(7, 7 + len(columns))]
    )
    returning = "id, water_source_id, sampled_at, quality, laboratory, created_at"
    return (
        f"INSERT INTO irrigation_water_quality_samples ({', '.join(names)}) "
        f"VALUES ({params}) RETURNING {returning}"
    )


def evidence(req: WaterQualitySampleRequest, actor_id: str) -> dict[str, Any]:
    record: dict[str, Any] = {"writer": "wat11_water_quality_samples", "recorded_by": actor_id}
    if req.report_ref:
        record["report_ref"] = req.report_ref
    if req.quality in DECISION_GRADE_QUALITIES:
        # The caller held DECISION_APPROVE: the route checks it before writing.
        record["decision_grade_approved_by"] = actor_id
    return record


def observed_columns(req: WaterQualitySampleRequest) -> list[str]:
    return [name for name in OBSERVATIONS if getattr(req, name) is not None]
