"""Read-only, same-statement comparison of owner projections for visible seasons."""

from dataclasses import asdict
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.canonical_nutrient_ledger import _hash, ledger_inconsistencies
from api.persisted_canonical_repositories import nutrient_ledger_from_row

Identifier = Annotated[str, Field(min_length=1, max_length=128)]


class NutrientScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    field_id: Identifier
    season_ids: list[Identifier] = Field(min_length=2, max_length=24)

    @model_validator(mode="after")
    def unique_seasons(self):
        if len(set(self.season_ids)) != len(self.season_ids):
            raise ValueError("distinct season identifiers required")
        return self


async def stored_nutrient_seasons(conn, tenant_id: str, scope: NutrientScope) -> dict:
    # v226 is tenant-scoped. Resolve visible field and season via the same RLS
    # context as v287. Do not select a winner for conflicting snapshot times.
    records = await conn.fetch(
        """
        WITH ranked AS (
            SELECT l.*, s.status AS season_status,
                   rank() OVER (PARTITION BY l.season_id ORDER BY l.as_of DESC) AS r
              FROM canonical_nutrient_ledgers l
              JOIN fields f ON f.field_id=l.field_id AND f.tenant_id=l.tenant_id
              JOIN seasons s ON s.field_id=l.field_id AND s.season_id=l.season_id
                             AND s.tenant_id=l.tenant_id
                             AND s.status IN ('active', 'closed')
             WHERE l.tenant_id=$1::uuid AND l.field_id=$2 AND l.season_id=ANY($3::text[])
               AND l.as_of <= transaction_timestamp()
        )
        SELECT * FROM ranked WHERE r=1 ORDER BY as_of, season_id LIMIT 25
        """,
        tenant_id,
        scope.field_id,
        scope.season_ids,
    )
    if len(records) != len(scope.season_ids) or {r["season_id"] for r in records} != set(
        scope.season_ids
    ):
        raise ValueError("missing or ambiguous owner projections")
    rows = []
    previous = {}
    seen = set()
    for record in records:
        ledger = nutrient_ledger_from_row(record)
        if (
            ledger.tenant_id != tenant_id
            or ledger.field_id != scope.field_id
            or ledger_inconsistencies(ledger)
        ):
            raise ValueError("invalid owner projection")
        for operation_id in ledger.verified_operation_ids:
            if operation_id in seen:
                raise ValueError("duplicate verified operation")
            seen.add(operation_id)
        changes = {}
        for b in ledger.balances:
            old = previous.get(b.nutrient)
            changes[b.nutrient] = (
                round(b.remaining_requirement_kg_ha - old.remaining_requirement_kg_ha, 6)
                if old and old.actionable and b.actionable
                else None
            )
        rows.append(
            {
                "season_id": ledger.season_id,
                "season_status": record["season_status"],
                "crop_id": ledger.crop_id,
                "as_of": ledger.as_of.isoformat(),
                "ledger_digest": ledger.ledger_digest,
                "status": ledger.status,
                "limitations": list(ledger.limitations),
                "balances": [asdict(b) for b in ledger.balances],
                "remaining_change_kg_ha": changes,
            }
        )
        previous = {b.nutrient: b for b in ledger.balances}
    report = {
        "field_id": scope.field_id,
        "basis": "owner_ledger_snapshots_ordered_by_as_of_without_surplus_carryover",
        "advisory_only": True,
        "seasons": rows,
    }
    return {**report, "comparison_digest": _hash({"tenant_id": tenant_id, **report})}
