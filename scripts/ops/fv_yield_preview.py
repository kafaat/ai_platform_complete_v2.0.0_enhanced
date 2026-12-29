"""Review a scoped harvest without changing data. Run from the repository root:

PYTHONPATH=services/sahool-platform python scripts/ops/fv_yield_preview.py --schema
PYTHONPATH=services/sahool-platform python scripts/ops/fv_yield_preview.py snapshot.json --scope authorised.json --fingerprint
PYTHONPATH=services/sahool-platform python scripts/ops/fv_yield_preview.py snapshot.json --scope authorised.json

Start with empty tickets and supply a separately authorised Scope JSON.
Match the returned source_digest to each scale ticket only after checking
the entire load manifest. Re-run with tickets and optionally --previous
<report_digest>. Reconcile any changed source before reusing scale tickets.
"control" is the reserved comparison treatment. Each pass must be a single
homogeneous allocation of non-overlapping equal-area samples in EPSG:4326,
CSV columns longitude,latitude,yield_kg_ha,moisture_pct or PA-003 GeoJSON.
Use null for unrecorded cultivar, water or cost. No writes or authentication.
Pass --manifest owner.json for a separately issued load register. Obtain its
schema with --manifest-schema. The register must carry the same source digest,
each load once and its exact net scale measurement before moisture adjustment.
In this mode, omit field_variable_cost to suppress all margin estimates. Supply
the independently reconciled field total in scope currency to check allocations.
The register is operator-supplied evidence. Its origin is not authenticated.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from api.yield_map_ingestion import YieldMapIngestRequest, parse_yield_map
from core.yield_map_processing import _moisture_adjust, process_yield_records
from pydantic import BaseModel, ConfigDict, Field, model_validator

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
    cultivar: Name | None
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
        if self.cultivar == "unrecorded":
            raise ValueError("use null for an unrecorded cultivar")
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


class ExpectedLoad(Record):
    load_id: Name
    ticket_id: Name
    combine_id: Name
    scale_id: Name
    scale_calibration_ref: Name
    net_kg: Positive
    moisture_pct: Humidity


class LoadManifest(Record):
    scope: Scope
    revision: Name
    source_digest: Digest
    loads: list[ExpectedLoad] = Field(min_length=1, max_length=20000)
    field_variable_cost: Value | None = None

    @model_validator(mode="after")
    def unique_loads(self):
        for key in ("load_id", "ticket_id"):
            if len({getattr(row, key) for row in self.loads}) != len(self.loads):
                raise ValueError(f"duplicate manifest {key}")
        return self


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


def _parse_pass(p: Pass):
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
    for record in parsed.records:
        if any(record.attributes.get(key, value) != value for key, value in identities.items()):
            raise ValueError("sample assignment contradicts pass scope")
    return parsed


def _mass(p: Pass, standard: float, seen: set):
    parsed = _parse_pass(p)
    rows = []
    for record in parsed.records:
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


def _reconcile_manifest(snapshot: Snapshot, manifest: LoadManifest, digest: str):
    if manifest.scope != snapshot.scope or manifest.source_digest != digest:
        raise ValueError("manifest scope or source mismatch")
    expected = {row.ticket_id: row for row in manifest.loads}
    if set(expected) != {ticket.ticket_id for ticket in snapshot.tickets}:
        raise ValueError("manifest coverage mismatch")
    for ticket in snapshot.tickets:
        load = expected[ticket.ticket_id]
        net = Decimal(str(ticket.gross_kg)) - Decimal(str(ticket.tare_kg))
        if net != Decimal(str(load.net_kg)) or any(
            getattr(load, key) != getattr(ticket, key)
            for key in ("combine_id", "scale_id", "scale_calibration_ref", "moisture_pct")
        ):
            raise ValueError("manifest measurement mismatch")
    cost = manifest.field_variable_cost
    if cost is not None:
        allocations = [p.variable_cost for p in snapshot.passes]
        if None in allocations or sum(Decimal(str(v)) for v in allocations) != Decimal(str(cost)):
            raise ValueError("field cost allocations do not match manifest")
    return {
        "revision": manifest.revision,
        "manifest_digest": _digest(manifest.model_dump()),
        "load_tickets": {row.load_id: row.ticket_id for row in manifest.loads},
        "field_variable_cost": cost,
    }


def preview(
    snapshot: Snapshot,
    *,
    expected_scope: Scope,
    previous_report_digest: str | None = None,
    manifest: LoadManifest | None = None,
):
    """Always recompute. Reject stale scale evidence, withhold incomplete economics."""
    # Frozen models can still contain mutable lists. Recheck identity before aggregation.
    snapshot.check_scope()
    if manifest is not None:
        manifest.unique_loads()
    if snapshot.scope != expected_scope:
        raise ValueError("scope mismatch")
    digest = source_digest(snapshot)
    receipt = _reconcile_manifest(snapshot, manifest, digest) if manifest is not None else None
    price = snapshot.price_per_tonne
    if manifest is not None and manifest.field_variable_cost is None:
        price = None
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
            **_summary([item], price),
            "monitor_standard_kg": kg,
            "processing_digest": qc,
        }
        for key, group in groups.items():
            group[getattr(p, key) or "unrecorded"].append(item)
    summaries = {
        key: {label: _summary(values, price) for label, values in group.items()}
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
        "field": _summary(adjusted, price),
        "groups": summaries,
        "passes": passes,
    }
    if receipt is not None:
        report["load_reconciliation"] = receipt
        if manifest.field_variable_cost is None:
            report["limitations"].append("margin_withheld_missing_field_cost_control")
    report_id = _digest(report)
    return {
        **report,
        "report_digest": report_id,
        "previous_invalidated": None
        if previous_report_digest is None
        else previous_report_digest != report_id,
    }


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read(path):
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("file too large")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("snapshot", type=Path, nargs="?")
    parser.add_argument("--scope", type=Path)
    parser.add_argument("--previous", help="prior report digest")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--fingerprint", action="store_true")
    modes.add_argument("--schema", action="store_true")
    modes.add_argument("--manifest-schema", action="store_true")
    parser.add_argument("--manifest", type=Path, help="separate expected load register")
    args = parser.parse_args(argv)
    if args.manifest and (args.fingerprint or args.schema or args.manifest_schema):
        parser.error("--manifest requires a report")
    if args.manifest_schema:
        print(json.dumps(LoadManifest.model_json_schema(), indent=2))
        return
    if args.schema:
        print(json.dumps(Snapshot.model_json_schema(), indent=2))
        return
    if not args.snapshot or not args.scope:
        parser.error("provide snapshot and --scope")
    try:
        scope = Scope.model_validate(_read(args.scope))
        snapshot = Snapshot.model_validate(_read(args.snapshot))
        if scope != snapshot.scope:
            raise ValueError("scope mismatch")
        if args.fingerprint:
            body = {"source_digest": source_digest(snapshot)}
        else:
            manifest = LoadManifest.model_validate(_read(args.manifest)) if args.manifest else None
            body = preview(
                snapshot,
                expected_scope=scope,
                previous_report_digest=args.previous,
                manifest=manifest,
            )
        print(json.dumps(body, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, TypeError, ArithmeticError, RecursionError) as exc:
        # Never echo caller-owned data in a validation error.
        parser.error(
            f"harvest review refused ({type(exc).__name__}): check scope, records, tickets and source revision"
        )


if __name__ == "__main__":
    main()
