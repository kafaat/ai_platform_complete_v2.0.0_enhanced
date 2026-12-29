"""Read-only farm drilldown. Run PYTHONPATH=services/sahool-platform python -m
scripts.ops.fv_yield_farm inputs.json --registry authorised.json [--previous DIGEST].
Use --schema for both JSON contracts. The registry is an independent list of
field scopes, saved zones and performed treatment footprints (including control).
Use EPSG:4326 polygons and one equal-area harvest cell per source_record_id.
Each sample must carry combine_id, calibration_ref and yield_unit (kg/ha).
Split passes at treatment and zone boundaries before reconciliation.
Areas use a local approximation for small fields, with 1% relative tolerance.
The farm total covers selected harvest only. No device or operator is authenticated.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from math import cos, fsum, isclose, radians
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter
from shapely import STRtree
from shapely.errors import GEOSException
from shapely.geometry import Point

from scripts.ops.fv_geo import _polygon
from scripts.ops.fv_yield_preview import (
    LoadManifest,
    Name,
    Record,
    Scope,
    Snapshot,
    _digest,
    _parse_pass,
    _read,
    preview,
)


class Zone(Record):
    geometry: dict
    soil_ref: Name | None = None


class Application(Record):
    treatment: Name
    geometry: dict


class RegistryField(Record):
    scope: Scope
    boundary: dict
    zones: dict[Name, Zone] = Field(min_length=1)
    applications: dict[Name, Application] = Field(min_length=1)


class Harvest(Record):
    snapshot: Snapshot
    manifest: LoadManifest | None = None
    cells: dict[Name, dict] = Field(min_length=1)


class Farm(Record):
    fields: list[Harvest] = Field(min_length=1, max_length=1000)
    filters: dict[
        Literal["combine_id", "cultivar", "zone_id", "treatment", "field_id", "pass_id"], Name
    ] = Field(default_factory=dict)


_REGISTRY = TypeAdapter(Annotated[list[RegistryField], Field(min_length=1, max_length=1000)])


def _disjoint(polygons):
    tree = STRtree(polygons)
    for i, polygon in enumerate(polygons):
        for j in tree.query(polygon):
            if j < i and polygon.intersection(polygons[j]).area > 0:
                raise ValueError("overlapping footprints")


def _verify(harvest, owner, boundary):
    # Same small-field approximation as polygon_area_ha, without rounding each
    # cell to 0.01 ha. A common latitude keeps adjacent areas additive.
    _, south, _, north = boundary.bounds
    ha_per_degree_squared = 111_320**2 * cos(radians((north + south) / 2)) / 10_000
    zones = {k: _polygon(v.geometry) for k, v in owner.zones.items()}
    applications = {k: _polygon(v.geometry) for k, v in owner.applications.items()}
    if not all(boundary.covers(g) for g in [*zones.values(), *applications.values()]):
        raise ValueError("geometry outside field")
    _disjoint(list(zones.values()))
    _disjoint(list(applications.values()))
    cells = {k: _polygon(g) for k, g in harvest.cells.items()}
    _disjoint(list(cells.values()))
    calibrations = {}
    traces = {}
    for p in harvest.snapshot.passes:
        application = owner.applications.get(p.application_ref)
        if p.zone_id not in zones or application is None or application.treatment != p.treatment:
            raise ValueError("unmatched zone or treatment")
        parsed = _parse_pass(p)
        covered = []
        for row in parsed.records:
            attrs = row.attributes
            calibration = attrs.get("calibration_ref")
            if (
                not isinstance(calibration, str)
                or not calibration.strip()
                or calibration.strip() != calibration
                or attrs.get("combine_id") != p.combine_id
                or attrs.get("yield_unit") != "kg/ha"
                or calibrations.setdefault(p.combine_id, calibration) != calibration
            ):
                raise ValueError("missing or inconsistent combine calibration or units")
            cell = cells.pop(row.source_record_id, None)
            if (
                cell is None
                or not cell.contains(Point(row.longitude, row.latitude))
                or not zones[p.zone_id].covers(cell)
                or not applications[p.application_ref].covers(cell)
            ):
                raise ValueError("unmatched harvest cell, area or assignment")
            area = cell.area * ha_per_degree_squared
            if not isclose(area, p.area_ha / len(parsed.records), rel_tol=0.01):
                raise ValueError("harvest cell area mismatch")
            covered.append(area)
        traces[p.pass_id] = dict(
            covered_ha=fsum(covered),
            calibration_ref=calibrations[p.combine_id],
            yield_unit="kg/ha",
            source_sha256=parsed.source_sha256,
            source_record_ids=[r.source_record_id for r in parsed.records],
        )
    if cells:
        raise ValueError("unassigned harvest cells")
    return traces, {key: zone.area * ha_per_degree_squared for key, zone in zones.items()}


def _summary(rows):
    area = fsum(r["area_ha"] for r in rows)
    mass = fsum(r["adjusted_kg"] for r in rows)
    return dict(area_ha=area, adjusted_kg=mass, yield_kg_ha=mass / area if area else None)


def farm_preview(data, *, expected_fields, previous_report_digest=None):
    farm = Farm.model_validate(data)
    registry = _REGISTRY.validate_python(expected_fields)
    owners = {r.scope.field_id: r for r in registry}
    ids = {h.snapshot.scope.field_id for h in farm.fields}
    if ids != owners.keys() or len(ids) != len(farm.fields) or len(ids) != len(registry):
        raise ValueError("field scope coverage mismatch")
    boundaries = {k: _polygon(v.boundary) for k, v in owners.items()}
    _disjoint(list(boundaries.values()))
    scope = registry[0].scope.model_dump(exclude={"field_id", "boundary_revision"})
    standard = farm.fields[0].snapshot.standard_moisture_pct
    fields = {}
    tickets = set()
    loads = set()
    for harvest in farm.fields:
        snap = harvest.snapshot
        key = snap.scope.field_id
        owner = owners[key]
        if (
            any(getattr(snap.scope, k) != v for k, v in scope.items())
            or snap.standard_moisture_pct != standard
        ):
            raise ValueError("incompatible farm scope or moisture basis")
        report = preview(snap, expected_scope=owner.scope, manifest=harvest.manifest)
        ticket_ids = defaultdict(list)
        for t in snap.tickets:
            ticket_ids[t.combine_id].append(t.ticket_id)
            if t.ticket_id in tickets:
                raise ValueError("duplicate farm ticket")
            tickets.add(t.ticket_id)
        if harvest.manifest:
            for load in harvest.manifest.loads:
                if load.load_id in loads:
                    raise ValueError("duplicate farm load")
                loads.add(load.load_id)
        traces, areas = _verify(harvest, owner, boundaries[key])
        selected = defaultdict(dict)
        for pid, row in report["passes"].items():
            # Match the grouping vocabulary of the field report while preserving null in the row.
            dimensions = {**row, "field_id": key, "cultivar": row["cultivar"] or "unrecorded"}
            if all(dimensions[k] == v for k, v in farm.filters.items()):
                selected[row["zone_id"]][pid] = {**row, **traces[pid]}
        zones = {}
        for zid, passes in selected.items():
            summary = _summary(passes.values())
            zones[zid] = dict(
                summary=summary,
                soil_ref=owner.zones[zid].soil_ref,
                area_ha=areas[zid],
                coverage_fraction=fsum(r["covered_ha"] for r in passes.values()) / areas[zid],
                passes=passes,
            )
        if zones:
            fields[key] = dict(
                summary=_summary([z["summary"] for z in zones.values()]),
                zones=zones,
                boundary_revision=snap.scope.boundary_revision,
                field_report_digest=report["report_digest"],
                combine_factors=report["combine_factors"],
                ticket_ids_by_combine=dict(ticket_ids),
                limitations=report["limitations"],
            )
    result = dict(
        schema="fv-yield-farm.v1",
        authority="preview_only",
        scope=scope,
        limitations=[
            "operator_supplied_registry_and_calibration",
            "selected_harvest_only",
            "approximate_local_cell_area_tolerance_1_percent",
        ],
        standard_moisture_pct=standard,
        filters=farm.filters,
        fields=fields,
        source_digest=_digest(
            [farm.model_dump(exclude={"filters"}), [r.model_dump() for r in registry]]
        ),
        farm=_summary([f["summary"] for f in fields.values()]),
    )
    digest = _digest(result)
    return {
        **result,
        "report_digest": digest,
        "previous_invalidated": None
        if previous_report_digest is None
        else digest != previous_report_digest,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="?", type=Path)
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--previous")
    parser.add_argument("--schema", action="store_true")
    args = parser.parse_args(argv)
    if args.schema:
        print(
            json.dumps(
                dict(inputs=Farm.model_json_schema(), registry=_REGISTRY.json_schema()), indent=2
            )
        )
        return
    if not args.inputs or not args.registry:
        parser.error("provide inputs and --registry")
    try:
        result = farm_preview(
            _read(args.inputs),
            expected_fields=_read(args.registry),
            previous_report_digest=args.previous,
        )
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except (
        OSError,
        ValueError,
        TypeError,
        ArithmeticError,
        RecursionError,
        GEOSException,
        IndexError,
    ):
        parser.error("farm review refused: check registry, records, geometry and tickets")


if __name__ == "__main__":
    main()
