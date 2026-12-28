"""Read-only harvest review. Run on a caller-authorized, complete field snapshot.

Each pass contains a PA-003 map of equal-area, non-overlapping sample cells.
Areas, scope, treatment assignment and ledger/meter references are declarations
from the data owner. This preview neither authenticates nor approves them.
Tickets represent disjoint loads covering a complete combine in this snapshot.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import defaultdict
from decimal import Decimal
from typing import Annotated, Literal

from api.yield_map_ingestion import YieldMapIngestRequest, parse_yield_map
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.yield_map_processing import _moisture_adjust, process_yield_records

Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^\S(?:.*\S)?$")]
Positive = Annotated[float, Field(gt=0, le=1e12)]
Value = Annotated[float, Field(ge=0, le=1e12)]
Humidity = Annotated[float, Field(ge=0, lt=100)]
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)


class Scope(Record):
    tenant_id: Name
    farm_id: Name
    field_id: Name
    season_id: Name
    boundary_revision: Name
    crop: Name
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]


class Pass(Record):
    scope: Scope
    combine_id: Name
    pass_id: Name
    zone_id: Name
    cultivar: Name
    treatment: Name
    application_ref: Name
    area_ha: Positive
    water_m3: Value | None = None
    meter_allocation_ref: Name | None = None
    variable_cost: Value | None = None
    cost_allocation_ref: Name | None = None
    source_format: Literal["geojson", "csv"]
    payload: str | dict

    @model_validator(mode="after")
    def check_references(self):
        for value, ref in (
            (self.variable_cost, self.cost_allocation_ref),
            (self.water_m3, self.meter_allocation_ref),
        ):
            if (value is None) != (ref is None):
                raise ValueError("each cost or water measurement must have an allocation reference")
        return self


class Ticket(Record):
    scope: Scope
    ticket_id: Name
    scale_id: Name
    scale_calibration_ref: Name
    combine_id: Name
    gross_kg: Positive
    tare_kg: Value
    moisture_pct: Humidity
    source_digest: Digest


class Snapshot(Record):
    scope: Scope
    standard_moisture_pct: Humidity
    price_per_tonne: Positive | None = None
    price_ref: Name | None = None
    passes: list[Pass] = Field(min_length=1, max_length=20000)
    tickets: list[Ticket] = Field(default_factory=list, max_length=20000)

    @model_validator(mode="after")
    def check_scope(self):
        if (self.price_per_tonne is None) != (self.price_ref is None):
            raise ValueError("price and reference must be supplied together")
        for record in [*self.passes, *self.tickets]:
            if record.scope != self.scope:
                raise ValueError("scope mismatch")
        for name in ("pass_id", "meter_allocation_ref", "cost_allocation_ref", "ticket_id"):
            rows = self.tickets if name == "ticket_id" else self.passes
            values = [getattr(row, name) for row in rows if getattr(row, name) is not None]
            if len(set(values)) != len(values):
                raise ValueError(f"duplicate {name}")
        return self


def _digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def source_digest(snapshot: Snapshot) -> str:
    """Bind tickets to an exact source set, including attribution and area."""
    return _digest(snapshot.model_dump(exclude={"tickets"}))


def _mass(p: Pass, standard: float, seen: set):
    if isinstance(p.payload, str):
        header = next(csv.reader(io.StringIO(p.payload)), [])
        if len(set(header)) != len(header):
            raise ValueError("duplicate yield columns")
    elif "crs" in p.payload:
        raise ValueError("use WGS84 GeoJSON without a legacy CRS override")
    identities = {
        **p.scope.model_dump(),
        "pass_id": p.pass_id,
        "zone_id": p.zone_id,
        "combine_id": p.combine_id,
        "cultivar": p.cultivar,
        "treatment": p.treatment,
        "application_ref": p.application_ref,
    }
    parsed = parse_yield_map(
        YieldMapIngestRequest(
            source_name=p.pass_id,
            source_format=p.source_format,
            payload=p.payload,
            season_id=p.scope.season_id,
            idempotency_key="preview",
        )
    )
    rows = []
    for record in parsed.records:
        if any(record.attributes.get(key, value) != value for key, value in identities.items()):
            raise ValueError("sample assignment contradicts pass scope")
        if record.moisture_pct is None or not 0 <= record.moisture_pct < 100:
            raise ValueError("valid sample moisture required")
        key = (round(record.longitude, 8), round(record.latitude, 8))
        if key in seen:
            raise ValueError("overlapping harvest sample locations")
        seen.add(key)
        rows.append(record.model_dump(mode="json"))
    qc = process_yield_records(
        source_sha256=parsed.source_sha256, rows=rows, standard_moisture_pct=standard
    )
    if not qc.samples or qc.accepted_record_count != len(rows):
        raise ValueError(f"review pass before calibration: {qc.limitations}")
    # Reuse the wet-basis correction before rounding for mass conservation.
    kg = (
        sum(_moisture_adjust(r.yield_kg_ha, r.moisture_pct, standard) for r in parsed.records)
        * p.area_ha
        / len(rows)
    )
    return kg, qc.processing_digest


def _summary(items, price):
    area = sum(p.area_ha for p, kg in items)
    mass = sum(kg for p, kg in items)
    water = (
        sum(p.water_m3 for p, kg in items)
        if all(p.water_m3 is not None for p, kg in items)
        else None
    )
    cost = (
        sum(Decimal(str(p.variable_cost)) for p, kg in items)
        if all(p.variable_cost is not None for p, kg in items)
        else None
    )
    margin = None
    if cost is not None and price is not None:
        margin = (Decimal(str(mass)) * Decimal(str(price)) / 1000 - cost) / Decimal(str(area))
    return dict(
        pass_ids=sorted(p.pass_id for p, kg in items),
        area_ha=area,
        adjusted_kg=mass,
        yield_kg_ha=mass / area,
        water_m3=water,
        kg_per_m3=mass / water if water else None,
        variable_cost=float(cost) if cost is not None else None,
        estimated_margin_per_ha=float(margin) if margin is not None else None,
    )


def preview(
    snapshot: Snapshot, *, expected_scope: Scope, previous_report_digest: str | None = None
):
    """Always recompute. Reject stale scale evidence, withhold incomplete economics."""
    if snapshot.scope != expected_scope:
        raise ValueError("scope mismatch")
    digest = source_digest(snapshot)
    standard = snapshot.standard_moisture_pct
    scale = defaultdict(float)
    for ticket in snapshot.tickets:
        if ticket.source_digest != digest:
            raise ValueError("stale scale reconciliation: source changed")
        if ticket.gross_kg <= ticket.tare_kg:
            raise ValueError("gross weight must exceed tare")
        scale[ticket.combine_id] += _moisture_adjust(
            ticket.gross_kg - ticket.tare_kg, ticket.moisture_pct, standard
        )
    if set(scale) != {p.combine_id for p in snapshot.passes}:
        raise ValueError("ticket coverage must match combines exactly")
    raw = defaultdict(float)
    seen = set()
    masses = {}
    for p in snapshot.passes:
        kg, qc = _mass(p, standard, seen)
        if not kg > 0:
            raise ValueError("positive mass required")
        raw[p.combine_id] += kg
        masses[p.pass_id] = (kg, qc)
    factors = {key: scale[key] / total for key, total in raw.items()}
    groups = {key: defaultdict(list) for key in ("zone_id", "cultivar", "treatment", "combine_id")}
    passes = {}
    adjusted = []
    for p in snapshot.passes:
        kg, qc = masses[p.pass_id]
        item = (p, kg * factors[p.combine_id])
        adjusted.append(item)
        passes[p.pass_id] = {
            **p.model_dump(exclude={"scope", "payload"}),
            **_summary([item], snapshot.price_per_tonne),
            "monitor_standard_kg": kg,
            "processing_digest": qc,
        }
        for key, group in groups.items():
            group[getattr(p, key)].append(item)
    summaries = {
        key: {label: _summary(values, snapshot.price_per_tonne) for label, values in group.items()}
        for key, group in groups.items()
    }
    treatments = summaries["treatment"]
    control = treatments.get("control", {}).get("estimated_margin_per_ha")
    for row in treatments.values():
        margin = row["estimated_margin_per_ha"]
        row["margin_delta_vs_control_per_ha"] = (
            None if control is None or margin is None else margin - control
        )
    report = {
        "schema": "fv-yield.v1",
        "scope": snapshot.scope.model_dump(),
        "source_digest": digest,
        "standard_moisture_pct": standard,
        "price_per_tonne": snapshot.price_per_tonne,
        "price_ref": snapshot.price_ref,
        "tickets": [t.model_dump(exclude={"scope", "source_digest"}) for t in snapshot.tickets],
        "authority": "preview_only",
        "limitations": [
            "owner_declared_pass_areas_and_allocations",
            "equal_area_samples",
            "descriptive_comparison_only",
            "scale_custody_and_complete_loads_require_independent_review",
        ],
        "combine_factors": factors,
        "field": _summary(adjusted, snapshot.price_per_tonne),
        "groups": summaries,
        "passes": passes,
    }
    report_id = _digest(report)
    return {
        **report,
        "report_digest": report_id,
        "previous_invalidated": None
        if previous_report_digest is None
        else previous_report_digest != report_id,
    }
