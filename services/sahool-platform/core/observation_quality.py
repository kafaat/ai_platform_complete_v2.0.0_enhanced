"""Verified coverage for the existing observation matrix, never a prescription."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from core.canonical_field_state import DecisionScope
from core.measurement_catalog import DERIVED_CODES, MEASUREMENT_CODES, measurement_catalog
from shared.agronomy.numeric_validation import NumericInputError, finite_number
from shared.soil_sampling_guidance import sample_currency_limitation

# Matrix codes are assigned to readers, never to a user-supplied file or a UI control.
OBSERVATION_READERS = {
    "O1": "active_season.cultivar",
    "O2": "active_season.sowing_date",
    "O5": "field.area_ha",
    "P1": "canonical_phenology.agronomist_observation",
    "S3": "approved_soil.ec_dsm",
    "S4": "approved_soil.ph",
    "S7": "approved_soil.organic_matter_pct",
    "S8": "approved_soil.hydrometer_fractions",
    "I3": "active_sources.water_ec_ds_m",
    "I4": "active_sources.certified_lab_ph",
    "L3": "recorded_sprays.phi",
    **{
        code: "derived." + code if code in DERIVED_CODES else "field_measurements." + code
        for code in sorted(MEASUREMENT_CODES)
    },
}


CONTEXT_ONLY = frozenset(r["code"] for r in measurement_catalog() if r["usage"] != "field")


@dataclass(frozen=True)
class FieldObservations:
    scope: DecisionScope
    # An observable is present only if accepted by its authoritative reader.
    evidence: tuple[tuple[str, str], ...]
    context_only: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.scope.tenant_id


def measurement(value, *, minimum=None, maximum=None) -> float | None:
    """An optional owner reading must already be numeric. Preserve explicit zeros."""
    if type(value) not in (float, int):
        return None
    try:
        number = finite_number(value, "measurement")
    except NumericInputError:
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def nonnegative(value) -> bool:
    return measurement(value, minimum=0) is not None


def _soil_observations(scope, soil, as_of):
    accepted = {}
    for analyte, unit, ceiling, method in (
        ("ec_dsm", "dS/m", None, None),
        ("ph", "1", 14, None),
        ("organic_matter_pct", "%", 100, "walkley_black"),
        ("sand_pct", "%", 100, "hydrometer"),
        ("silt_pct", "%", 100, "hydrometer"),
        ("clay_pct", "%", 100, "hydrometer"),
    ):
        row = soil.get(analyte)
        if not row:
            continue
        scope.check(row)
        method_code = str(row.get("method_code") or "").strip().casefold()
        if (
            row.get("available") is True
            and row.get("whole_field_review") is True
            and row.get("analyte") == analyte
            and row.get("unit") == unit
            and (method is None or method_code.replace("-", "_").replace(" ", "_") == method)
            and row.get("sampled_on_source") == "sampled_on"
            and row.get("result_id")
            and sample_currency_limitation(row.get("sampled_on"), as_of) is None
            and nonnegative(row.get("value"))
            and (ceiling is None or row["value"] <= ceiling)
        ):
            accepted[analyte] = row

    refs = {
        code: str(accepted[name]["result_id"])
        for name, code in (("ec_dsm", "S3"), ("ph", "S4"), ("organic_matter_pct", "S7"))
        if name in accepted
    }
    parts = [accepted.get(name) for name in ("sand_pct", "silt_pct", "clay_pct")]
    # Use the same tolerance as the laboratory entry boundary.
    if (
        all(part and part.get("sample_id") for part in parts)
        and len({(part["sample_id"], part["sampled_on"]) for part in parts}) == 1
        and len({part["result_id"] for part in parts}) == 3
        and abs(sum(part["value"] for part in parts) - 100) <= 1
    ):
        refs["S8"] = ",".join(str(part["result_id"]) for part in parts)
    return refs


def _current_lab_ph(verdict, as_of: date) -> bool:
    """I4 is a monthly lab observation of each source, independent of EC clearance."""
    if (
        not isinstance(verdict.get("water_source_id"), str)
        or not verdict["water_source_id"].strip()
        or not isinstance(verdict.get("water_quality_sample_id"), str)
        or not verdict["water_quality_sample_id"].strip()
        or verdict.get("water_quality_tier") != "certified"
        or measurement(verdict.get("certified_lab_ph"), minimum=0, maximum=14) is None
    ):
        return False
    try:
        at = datetime.fromisoformat(verdict["sampled_at"])
        if at.tzinfo is None:
            return False
        sampled = at.astimezone(UTC).date()
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    # The binding reader already clips by instant. Only this UTC calendar month's
    # dated evidence counts for the monthly matrix, never an older salinity sample.
    return as_of.replace(day=1) <= sampled <= as_of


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
    agronomist_stage_ref: str | None = None,
) -> FieldObservations:
    """Accept only owner-normalised units. Never infer varieties from crop names."""
    refs = {}
    if scope.season_id:
        if isinstance(cultivar, str) and cultivar.strip():
            refs["O1"] = scope.season_id
        if isinstance(sowing_date, date) and sowing_date <= as_of:
            refs["O2"] = scope.season_id
            if agronomist_stage_ref:
                refs["P1"] = agronomist_stage_ref
    if nonnegative(area_ha) and area_ha > 0:
        refs["O5"] = scope.material_digest
    refs.update(_soil_observations(scope, soil, as_of))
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
    if (
        verdicts
        and water.get("enforced") is True
        and all(_current_lab_ph(v, as_of) for v in verdicts)
        and len({v["water_source_id"] for v in verdicts}) == len(verdicts)
        and len({v["water_quality_sample_id"] for v in verdicts}) == len(verdicts)
    ):
        refs["I4"] = ",".join(str(v["water_quality_sample_id"]) for v in verdicts)
    if phi_refs:
        refs["L3"] = ",".join(phi_refs)
    return FieldObservations(scope, tuple(sorted(refs.items())))
