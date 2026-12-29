"""Verified coverage for the existing observation matrix, never a prescription."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

from core.canonical_field_state import DecisionScope
from shared.soil_sampling_guidance import sample_currency_limitation

# Matrix codes are assigned to readers, never to a user-supplied file or a UI control.
OBSERVATION_READERS = {
    "O1": "active_season.cultivar",
    "O2": "active_season.sowing_date",
    "O5": "field.area_ha",
    "S3": "approved_soil.ec_dsm",
    "S4": "approved_soil.ph",
    "I3": "active_sources.water_ec_ds_m",
    "L3": "recorded_sprays.phi",
}


@dataclass(frozen=True)
class FieldObservations:
    scope: DecisionScope
    # An observable is present only if accepted by its authoritative reader.
    evidence: tuple[tuple[str, str], ...]

    @property
    def name(self) -> str:
        return self.scope.tenant_id


def nonnegative(value) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def field_observations(
    scope: DecisionScope,
    *,
    as_of: date,
    cultivar: str | None,
    sowing_date: date | None,
    area_ha: float | None,
    soil: dict,
    water: dict | None,
    phi_refs: tuple[str, ...],
) -> FieldObservations:
    """Accept only owner-normalised units. Never infer varieties from crop names."""
    refs = {}
    if scope.season_id:
        if isinstance(cultivar, str) and cultivar.strip():
            refs["O1"] = scope.season_id
        if isinstance(sowing_date, date) and sowing_date <= as_of:
            refs["O2"] = scope.season_id
    if nonnegative(area_ha) and area_ha > 0:
        refs["O5"] = scope.material_digest
    for code, analyte in (("S3", "ec_dsm"), ("S4", "ph")):
        row = soil.get(analyte)
        if not row:
            continue
        scope.check(row)
        if (
            row.get("available") is True
            and row.get("analyte") == analyte
            and row.get("sampled_on_source") == "sampled_on"
            and row.get("result_id")
            and sample_currency_limitation(row.get("sampled_on"), as_of) is None
            and nonnegative(row.get("value"))
            and (code != "S4" or row["value"] <= 14)
        ):
            refs[code] = str(row["result_id"])
    if water:
        scope.check(water)
        for verdict in water.get("source_verdicts") or ():
            scope.check(verdict)
    verdicts = (water or {}).get("source_verdicts")
    if (
        verdicts
        and water.get("enforced") is True
        and all(
            v.get("status") == "clear"
            and v.get("water_quality_sample_id")
            and nonnegative(v.get("water_ec_ds_m"))
            for v in verdicts
        )
    ):
        refs["I3"] = ",".join(str(v["water_quality_sample_id"]) for v in verdicts)
    if phi_refs:
        refs["L3"] = ",".join(phi_refs)
    return FieldObservations(scope, tuple(sorted(refs.items())))
