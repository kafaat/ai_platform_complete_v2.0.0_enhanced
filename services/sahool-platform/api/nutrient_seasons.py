"""Read-only comparison of field budgets from owner-resolved seasonal evidence."""

from dataclasses import asdict, dataclass
from datetime import datetime
from math import isfinite

from api.canonical_nutrient_ledger import (
    CropNutrientDemand,
    NutrientApplication,
    SoilNutrientEvidence,
    _aware,
    _hash,
    build_canonical_nutrient_ledger,
    ledger_inconsistencies,
)


@dataclass(frozen=True)
class SeasonEvidence:
    tenant_id: str
    field_id: str
    season_id: str
    crop_id: str
    phenology_stage: str
    start: datetime
    as_of: datetime
    soil: SoilNutrientEvidence | None
    demand: CropNutrientDemand | None
    applications: tuple[NutrientApplication, ...]
    cultivar_id: str | None = None


def compare_nutrient_seasons(seasons: list[SeasonEvidence]) -> dict:
    """Compare successive seasonal snapshots, never treating surplus as measured stock.

    The caller resolves the evidence for one authorized field. These advisory
    numbers must not be used to book expenditure or issue application commands.
    """
    if len(seasons) < 2:
        raise ValueError("two or more seasons required")
    ordered = sorted(seasons, key=lambda s: _aware(s.start, "start"))
    subject = ordered[0].tenant_id, ordered[0].field_id
    seen_seasons: set[str] = set()
    seen_operations: set[str] = set()
    previous_end = None
    previous_balances = {}
    rows = []
    for season in ordered:
        if (season.tenant_id, season.field_id) != subject:
            raise ValueError("one tenant and field required")
        if season.season_id in seen_seasons:
            raise ValueError("duplicate season")
        seen_seasons.add(season.season_id)
        start = _aware(season.start, "start")
        end = _aware(season.as_of, "as_of")
        if previous_end is not None and start <= previous_end:
            raise ValueError("overlapping season windows")
        if season.soil:
            sampled = _aware(season.soil.sampled_at, "sampled_at")
            if sampled > end or (previous_end is not None and sampled <= previous_end):
                raise ValueError("soil evidence outside the comparison window")
        for app in season.applications:
            if app.operation_id in seen_operations:
                raise ValueError("repeated application")
            seen_operations.add(app.operation_id)
            if not start <= _aware(app.applied_at, "applied_at") <= end:
                raise ValueError("application outside its season")
            if type(app.verified) is not bool:
                raise ValueError("verification flag must be boolean")
        ledger = build_canonical_nutrient_ledger(
            tenant_id=season.tenant_id,
            field_id=season.field_id,
            season_id=season.season_id,
            crop_id=season.crop_id,
            cultivar_id=season.cultivar_id,
            phenology_stage=season.phenology_stage,
            as_of=end,
            season_start=start,
            soil=season.soil,
            demand=season.demand,
            applications=season.applications,
        )
        if ledger_inconsistencies(ledger):
            raise ValueError("inconsistent season ledger")
        if ledger.total_verified_cost is not None and not isfinite(ledger.total_verified_cost):
            raise ValueError("season cost overflow")
        # A partial sum of known prices is never a full season expense.
        credited = set(ledger.verified_operation_ids)
        complete = bool(credited) and all(
            op.operation_id in credited and op.cost_amount is not None for op in season.applications
        )
        deltas = {}
        for balance in ledger.balances:
            old = previous_balances.get(balance.nutrient)
            deltas[balance.nutrient] = (
                round(balance.remaining_requirement_kg_ha - old.remaining_requirement_kg_ha, 6)
                if old and old.actionable and balance.actionable
                else None
            )
        rows.append(
            {
                "season_id": season.season_id,
                "crop_id": season.crop_id,
                "start": start.isoformat(),
                "as_of": end.isoformat(),
                "ledger_digest": ledger.ledger_digest,
                "status": ledger.status,
                "limitations": list(ledger.limitations),
                "balances": [asdict(b) for b in ledger.balances],
                "remaining_change_kg_ha": deltas,
                "submitted_operations_cost": ledger.total_verified_cost if complete else None,
                "currency": ledger.currency if complete else None,
            }
        )
        previous_balances = {b.nutrient: b for b in ledger.balances}
        previous_end = end
    report = {
        "tenant_id": subject[0],
        "field_id": subject[1],
        "basis": "independent_season_snapshots_without_surplus_carryover",
        "seasons": rows,
    }
    return {**report, "comparison_digest": _hash(report)}
