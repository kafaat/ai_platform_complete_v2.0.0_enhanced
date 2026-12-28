"""Read-only, offline equipment analysis for one operation in one projected field.

The caller supplies an authorised scope, a field polygon and separately collected
segment measurements. Positions use a single UTM zone in metres, not lon/lat.
Each interval uses the START sample's switches, rates and interval fuel/energy.
Optional contiguous sections run from the driver's right to left along the
direction of travel, centered about the recorded antenna track. Every interval
requires all its own states. The end-only sample needs no switch details. Separate intervals are flat-ended strips, so curved
turns must be sampled adequately. Fuel and energy belong to the ORIGINAL interval,
never to a fraction selected on the map. Optional cumulative meter readings
span a single pass, including inactive and stationary intervals. Comparisons are
exact at the supplied decimal precision, without assuming a meter tolerance. No device or identity is authenticated
by this local calculation, and nothing is booked, approved or dispatched.
"""

from __future__ import annotations

from datetime import UTC, date
from decimal import Decimal
from math import fsum, isclose
from typing import Annotated, Literal

from core.isoxml_vrt import _VENDOR_UNITS, MachineProfile, ProductProfile
from core.machinery_as_applied import verify_machinery_as_applied
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from shapely.geometry import LineString, Point, Polygon, mapping
from shapely.ops import substring, unary_union

Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^\S+$")]
Metric = Annotated[float, Field(strict=True, ge=0, le=1e10, allow_inf_nan=False)]
Positive = Annotated[float, Field(strict=True, gt=0, le=1e10, allow_inf_nan=False)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
XY = tuple[Annotated[Metric, Field(ge=100000, le=900000)], Annotated[Metric, Field(le=10000000)]]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Scope(Record):
    tenant_id: Name
    field_id: Name
    season_id: Name
    machine_id: Name
    operation_id: Name
    boundary_version: Name
    crs: Annotated[str, Field(pattern=r"^EPSG:32[67](0[1-9]|[1-5][0-9]|60)$")]


class Section(Record):
    section_id: Name
    width_m: Positive


class SectionState(Record):
    active: StrictBool
    measured_rate: Metric | None = None


class Sample(Record):
    section_states: dict[Name, SectionState] | None = None
    sample_id: Name
    xy: XY
    observed_at: AwareDatetime
    accuracy_m: Metric
    active: StrictBool
    measured_rate: Metric | None = None
    fuel_l: Metric | None = None
    energy_kwh: Metric | None = None
    fault: Name | None = None


class Meter(Record):
    meter_id: Name
    first_sample_id: Name
    last_sample_id: Name
    start: Metric
    end: Metric


class Pass(Record):
    source_device_id: Name | None = None
    maintenance_ref: Name | None = None
    meters: dict[Literal["fuel_l", "energy_kwh"], Meter] = Field(default_factory=dict)
    sections: list[Section] | None = Field(default=None, min_length=1, max_length=128)
    scope: Scope
    pass_id: Name
    unit: Name
    width_m: Positive
    samples: list[Sample] = Field(min_length=2, max_length=50000)
    clip_m: tuple[Metric, Positive] | None = None


class PhosphorusSample(Record):
    scope: Scope
    zone_id: Name
    result_id: Name
    sample_id: Name
    sampled_on: date
    quality_status: Literal["approved"]
    analyte: Literal["phosphorus_mg_kg"]
    unit: Literal["mg/kg"]
    method_code: Name
    value_json: Metric


class Target(Record):
    phosphorus_sample: PhosphorusSample | None = None
    zone_id: Name
    ring: list[XY] = Field(min_length=4)
    rate: Metric
    lab_result_id: Name | None = None
    wheat_seed_class: Literal["low", "medium", "high"] | None = None


class Capability(Record):
    controller: Name
    task_controller_version: Name
    crop: Name
    operation: Name
    unit: Name
    function: Name


class Profile(Record):
    capabilities: list[Capability] = Field(default_factory=list)
    machine_id: Name
    vendor: Name
    controller: Name
    task_controller_version: Name
    supports_isoxml: StrictBool
    supported_units: list[Name] = Field(min_length=1)
    crops: list[Name] = Field(min_length=1)
    operations: list[Name] = Field(min_length=1)


class Receipt(Record):
    scope: Scope
    receipt_id: Name
    device_id: Name
    observed_at: AwareDatetime
    package_sha256: Digest
    prescription_digest: Digest


class Comparison(Record):
    artifact_id: Name
    package_sha256: Digest
    prescription_digest: Digest
    device_id: Name
    tolerance_pct: Metric
    receipt: Receipt


class Request(Record):
    required_function: Name | None = None
    comparison: Comparison | None = None
    scope: Scope
    field_ring: list[XY] = Field(min_length=4)
    holes: list[list[XY]] = Field(default_factory=list)
    as_of: AwareDatetime
    max_gap_s: Positive
    max_age_s: Positive
    max_accuracy_m: Positive
    crop: Name
    operation: Literal["seed", "fertilizer", "irrigation", "spray"]
    unit: Name
    profile: Profile | None = None
    passes: list[Pass] = Field(min_length=1)
    targets: list[Target] = Field(default_factory=list)
    yield_points: dict[Name, XY] = Field(default_factory=dict)

    @model_validator(mode="after")
    def consistent_device(self):
        source = self.passes[0].source_device_id
        if any(p.source_device_id != source for p in self.passes) or (
            source is not None
            and self.comparison is not None
            and self.comparison.device_id != source
        ):
            raise ValueError("inconsistent source device references")
        return self


def _polygon(ring, holes=()):
    if any(len(r) < 4 or r[0] != r[-1] for r in (ring, *holes)):
        raise ValueError("closed rings required")
    polygon = Polygon(ring, holes)
    if not polygon.is_valid or polygon.area <= 0:
        raise ValueError("invalid polygon")
    return polygon


def _compatibility(req):
    profile = req.profile
    if profile is None:
        return "missing_profile"
    if profile.machine_id != req.scope.machine_id:
        raise ValueError("machine scope mismatch")
    machine = MachineProfile(
        profile.vendor,
        profile.controller,
        profile.task_controller_version,
        set(profile.supported_units),
        profile.supports_isoxml,
    )
    # Never use the generic vendor fallback as evidence for a new controller.
    if (
        machine.normalized_vendor() not in _VENDOR_UNITS
        or machine.normalized_vendor() == "generic_isobus"
    ):
        return "unconfirmed_vendor"
    if (
        req.crop not in profile.crops
        or req.operation not in profile.operations
        or not machine.supports_isoxml
        or req.unit not in machine.effective_units()
    ):
        return "incompatible"
    if req.required_function is not None:
        if not profile.capabilities:
            return "missing_capabilities"
        required = Capability(
            controller=profile.controller,
            task_controller_version=profile.task_controller_version,
            crop=req.crop,
            operation=req.operation,
            unit=req.unit,
            function=req.required_function,
        )
        if required not in profile.capabilities:
            return "incompatible"
    return "declared_match_only"


def _validate_sections(track):
    layout = track.sections or []
    ids = {section.section_id for section in layout}
    if layout and (
        len(ids) != len(layout)
        or not isclose(fsum(section.width_m for section in layout), track.width_m, rel_tol=1e-12)
    ):
        raise ValueError("invalid section layout or total width")
    for i, sample in enumerate(track.samples):
        states = sample.section_states
        if states is None:
            if layout and i < len(track.samples) - 1:
                raise ValueError("missing section switches")
            continue
        if not layout or states.keys() != ids or sample.measured_rate is not None:
            raise ValueError("section identity or rate source mismatch")
        if sample.active != any(state.active for state in states.values()):
            raise ValueError("master switch mismatch")
        if any(
            not state.active and state.measured_rate not in (0, None) for state in states.values()
        ):
            raise ValueError("positive rate on inactive section")


def _swaths(part, track, sample):
    if not track.sections:
        yield None, part.buffer(track.width_m / 2, cap_style=2), sample.measured_rate
        return
    (x, y), (u, v) = part.coords
    nx, ny = (y - v) / part.length, (u - x) / part.length

    def edge(offset):
        return (x + nx * offset, y + ny * offset), (u + nx * offset, v + ny * offset)

    offset = -track.width_m / 2
    for section in track.sections:
        a, b = edge(offset)
        offset += section.width_m
        state = sample.section_states[section.section_id]
        if state.active:
            c, d = edge(offset)
            strip = Polygon([a, b, d, c])
            if not strip.is_valid or strip.area <= 0:
                raise ValueError("unresolvable section width")
            yield section.section_id, strip, state.measured_rate


def _segments(req, track, boundary, seen):
    if track.scope != req.scope or track.unit != req.unit:
        raise ValueError("pass scope or unit mismatch")
    for s in track.samples:
        if s.sample_id in seen or s.observed_at > req.as_of:
            raise ValueError("duplicate or future sample")
        seen.add(s.sample_id)
    _validate_sections(track)
    total = LineString([s.xy for s in track.samples]).length
    start, stop = track.clip_m or (0, total)
    if track.clip_m and not 0 <= start < stop <= total:
        raise ValueError("invalid pass clip")
    station = 0.0
    for first, last in zip(track.samples[:-1], track.samples[1:], strict=True):
        dt = (last.observed_at - first.observed_at).total_seconds()
        if dt <= 0:
            raise ValueError("timestamps must increase")
        line = LineString([first.xy, last.xy])
        lo, hi = max(0, start - station), min(line.length, stop - station)
        station += line.length
        if not first.active or (hi <= lo and not (line.length == 0 and start <= station <= stop)):
            continue
        if dt > req.max_gap_s or max(first.accuracy_m, last.accuracy_m) > req.max_accuracy_m:
            yield [], {"sample_id": first.sample_id, "status": "gap_or_inaccurate"}
            continue
        if line.length == 0:
            yield [], {"sample_id": first.sample_id, "status": "stationary"}
            continue
        part = substring(line, lo, hi)
        pieces = []
        details = []
        outside = 0.0
        for sid, strip, rate in _swaths(part, track, first):
            inside = strip.intersection(boundary)
            outside += strip.difference(boundary).area
            if inside.area > 0:
                pieces.append((inside, rate))
            if sid is not None:
                details.append(
                    {
                        "section_id": sid,
                        "measured_rate": rate,
                        "covered_m2": inside.area,
                        "geometry": mapping(inside) if inside.area > 0 else None,
                    }
                )
        yield (
            pieces,
            {
                "sample_id": first.sample_id,
                "status": "observed",
                "geometry": mapping(unary_union([poly for poly, _ in pieces])) if pieces else None,
                "outside_m2": outside,
                "measured_rate": first.measured_rate,
                **({"sections": details} if details else {}),
                "source_interval_line": mapping(line),
                "source_interval_fuel_l": first.fuel_l,
                "source_interval_energy_kwh": first.energy_kwh,
            },
        )


def _reconcile_meter(track, unit):
    values = [getattr(s, unit) for s in track.samples[:-1]]
    total = None if None in values else sum(Decimal(str(v)) for v in values)
    result = {"interval_total": None if total is None else float(total)}
    meter = track.meters.get(unit)
    if meter is None:
        return {**result, "status": "missing_meter"}
    if (
        meter.first_sample_id != track.samples[0].sample_id
        or meter.last_sample_id != track.samples[-1].sample_id
        or meter.end < meter.start
    ):
        raise ValueError("meter reset or endpoint mismatch")
    delta = Decimal(str(meter.end)) - Decimal(str(meter.start))
    return {
        **result,
        "meter_id": meter.meter_id,
        "meter_delta": float(delta),
        "status": "incomplete" if total is None else "match" if total == delta else "mismatch",
    }


def _source_review(req, track, stale):
    """Review all source measurements independently of implement switches and map clips."""
    gaps = []
    poor = [s.sample_id for s in track.samples if s.accuracy_m > req.max_accuracy_m]
    intervals = []
    for first, last in zip(track.samples[:-1], track.samples[1:], strict=True):
        gap = (last.observed_at - first.observed_at).total_seconds() > req.max_gap_s
        if gap:
            gaps.append(first.sample_id)
        geometry = None
        if not gap and max(first.accuracy_m, last.accuracy_m) <= req.max_accuracy_m:
            geometry = mapping(
                Point(first.xy) if first.xy == last.xy else LineString([first.xy, last.xy])
            )
        intervals.append(
            {
                "sample_id": first.sample_id,
                "end_sample_id": last.sample_id,
                "active": first.active,
                "geometry": geometry,
                "fuel_l": first.fuel_l,
                "energy_kwh": first.energy_kwh,
            }
        )
    return {
        "has_gaps": bool(gaps or poor),
        "diagnostics": {
            "time_gap_after": gaps,
            "poor_accuracy": poor,
            "latest_fault_report": None if stale else track.samples[-1].fault,
            "maintenance_ref": track.maintenance_ref,
            "connection": "unknown",
        },
        "consumption": {
            "meter_identity_verified": False,
            "intervals": intervals,
            "fuel_l": _reconcile_meter(track, "fuel_l"),
            "energy_kwh": _reconcile_meter(track, "energy_kwh"),
        },
    }


def analyse_equipment(data: dict) -> dict:
    """Compare measured area-weighted rates with supplied targets, retaining missingness."""
    req = Request.model_validate(data)
    ProductProfile(req.operation, req.operation, req.unit)
    source_device_id = req.passes[0].source_device_id
    field = _polygon(req.field_ring, req.holes)
    seen = set()
    passes = {}
    strips = []
    tracks = {}
    for track in req.passes:
        if track.pass_id in passes:
            raise ValueError("duplicate pass")
        segments = list(_segments(req, track, field, seen))
        parts = [part for pieces, _ in segments for part in pieces]
        strips.extend(parts)
        tracks[track.pass_id] = unary_union([poly for poly, _ in parts])
        latest = track.samples[-1]
        stale = (req.as_of - latest.observed_at).total_seconds() > req.max_age_s
        point = Point(latest.xy)
        position = (
            "unknown"
            if stale or latest.accuracy_m > req.max_accuracy_m
            else (
                "ambiguous"
                if field.boundary.distance(point) <= latest.accuracy_m
                else "inside"
                if field.contains(point)
                else "outside"
            )
        )
        passes[track.pass_id] = {
            "segments": [row for _, row in segments],
            "position": position,
            "last_observation": latest.observed_at.isoformat(),
            "stale": stale,
            "faults": sorted({s.fault for s in track.samples if s.fault}),
            "covered_m2": tracks[track.pass_id].area,
            **_source_review(req, track, stale),
        }
    covered = unary_union([poly for poly, _ in strips])
    targets = {}
    zones = []
    for target in req.targets:
        area = _polygon(target.ring)
        if (
            target.zone_id in targets
            or not field.covers(area)
            or any(area.intersection(other).area > 0 for other in zones)
        ):
            raise ValueError("duplicate, overlapping or out-of-field target")
        zones.append(area)
        measurements = [
            (area.intersection(poly).area, rate) for poly, rate in strips if area.intersects(poly)
        ]
        observed = sum(n for n, rate in measurements if rate is not None)
        applied = sum(n * rate for n, rate in measurements if rate is not None)
        gross = sum(n for n, _ in measurements)
        mean = applied / observed if observed and observed == gross else None
        if target.wheat_seed_class is not None and (req.crop, req.operation) != ("wheat", "seed"):
            raise ValueError("wheat seed class only valid for wheat seeding")
        targets[target.zone_id] = {
            "wheat_scenario": _wheat_scenario(req, target, area.area),
            "sample_review": _phosphorus_review(req, target),
            "lab_reference_verified": False,
            "target_rate": target.rate,
            "mean_rate_over_traversals": mean,
            "difference": None if mean is None else mean - target.rate,
            "covered_m2": covered.intersection(area).area,
            "target_m2": area.area,
            "missing_rate_m2_traversed": gross - observed,
            "lab_result_id": target.lab_result_id,
        }
    # Never assign one yield point twice or silently resolve a shared edge.
    assignments = {}
    for key, xy in req.yield_points.items():
        matches = [pid for pid, geom in tracks.items() if geom.covers(Point(xy))]
        assignments[key] = {
            "pass_id": matches[0] if len(matches) == 1 else None,
            "status": "unique" if len(matches) == 1 else "ambiguous" if matches else "uncovered",
        }
    return {
        "comparison": _compare(req, targets),
        "scope": req.scope.model_dump(),
        "preview_only": True,
        "execution_allowed": False,
        "unit": req.unit,
        "crop": req.crop,
        "operation": req.operation,
        "compatibility": _compatibility(req),
        "required_function": req.required_function,
        "source_device_id": source_device_id,
        "device_identity_verified": False,
        "field_m2": field.area,
        "covered_m2": covered.area,
        "uncovered_m2": field.difference(covered).area,
        "repeated_traversal_m2": max(0, sum(poly.area for poly, _ in strips) - covered.area),
        "yield_assignments": assignments,
        "passes": passes,
        "zones": targets,
    }


def _phosphorus_review(req, target):
    sample = target.phosphorus_sample
    if sample is None:
        return None
    if (
        req.operation != "fertilizer"
        or req.crop != "wheat"
        or sample.scope != req.scope
        or sample.zone_id != target.zone_id
        or sample.result_id != target.lab_result_id
    ):
        raise ValueError("unbound phosphorus sample")
    from api.nutrient_4r import approved_sample_4r_plan

    plan = approved_sample_4r_plan(
        req.scope.field_id, [sample.model_dump()], as_of=req.as_of.astimezone(UTC).date()
    )
    if plan["evidence_ids"] != {"p_ppm": sample.result_id}:
        raise ValueError("sample not current or incompatible with Olsen-P")
    return {
        **sample.model_dump(mode="json"),
        "evidence_ids": plan["evidence_ids"],
        "validity_policy": plan["validity_policy"],
        "dose_authorized": False,
    }


def _wheat_scenario(req, target, area_m2):
    """Keep the legacy crop-table scenario separate from the operator's supplied target."""
    if target.wheat_seed_class is None:
        return None
    from api.prescriptions import (
        PrescriptionGenerator,
        ZoneCharacteristics,
        ZoneClass,
        prescription_to_dict,
    )

    scenario = PrescriptionGenerator().generate_seeding(
        req.scope.field_id,
        req.scope.season_id,
        "wheat",
        [ZoneCharacteristics(target.zone_id, ZoneClass(target.wheat_seed_class), area_m2 / 10000)],
    )
    zone = scenario.zones[0]
    if zone.zone_id != target.zone_id or zone.unit != "seeds/m²":
        raise ValueError("unexpected legacy seed unit or zone")
    return {
        "rate": zone.rate * (10000 if req.unit == "seeds/ha" else 1),
        "unit": req.unit,
        "draft": {
            **prescription_to_dict(scenario),
            "authoritative": False,
            "requires_agronomist_review": True,
        },
        "scope": req.scope.model_dump(),
        "total_seeds": scenario.total_amount,
        "source": "unvalidated_default_table",
        "requires_agronomist_review": True,
    }


def _compare(req, targets):
    """Reuse the rate tolerance contract, never promote a local file to a verified receipt."""
    contract = req.comparison
    if contract is None:
        return None
    r = contract.receipt
    if (
        r.scope != req.scope
        or r.device_id != contract.device_id
        or r.observed_at > req.as_of
        or any(p.samples[-1].observed_at > r.observed_at for p in req.passes)
    ):
        raise ValueError("receipt scope or time mismatch")
    if (r.package_sha256, r.prescription_digest) != (
        contract.package_sha256,
        contract.prescription_digest,
    ):
        raise ValueError("artifact or prescription mismatch")
    rows = [
        {"zone_id": zid, "unit": req.unit, "actual_rate": z["mean_rate_over_traversals"]}
        for zid, z in targets.items()
        if z["mean_rate_over_traversals"] is not None
    ]
    result = verify_machinery_as_applied(
        artifact_id=contract.artifact_id,
        expected_package_sha256=contract.package_sha256,
        expected_prescription_digest=contract.prescription_digest,
        expected_zones=[
            {"zone_id": z.zone_id, "rate": z.rate, "unit": req.unit} for z in req.targets
        ],
        receipt={
            **r.model_dump(mode="json"),
            "applied_zones": rows,
            "device_identity_verified": False,
        },
        allowed_rate_variance_pct=contract.tolerance_pct,
    )
    return {
        "artifact_id": contract.artifact_id,
        "receipt_id": r.receipt_id,
        "limitations": result.limitations,
        "outcome_eligible": False,
        "sampled_rates_within_tolerance": {
            v["zone_id"] if isinstance(v, dict) else v.zone_id: v["within_tolerance"]
            if isinstance(v, dict)
            else v.within_tolerance
            for v in result.zone_variances
        },
    }


def preview_vri(data: dict):
    """Replay the existing governed recommendation without invoking any controller."""
    from api.canonical_vri_prescription import build_governed_vri_prescription

    data = dict(data)
    receipt = data.pop("sector_receipt", None)
    if set(data) != {
        "tenant_id",
        "field_id",
        "season_id",
        "machine_id",
        "hourly_mpc_schedule",
        "irrigation_capability",
        "commissioning_gate",
        "management_zones",
        "machine_geometry",
    }:
        raise ValueError("expected canonical VRI inputs")
    result = build_governed_vri_prescription(**data).to_dict()
    preview = {"recommendation": result, "preview_only": True, "execution_allowed": False}
    if receipt is not None:
        if __package__:
            from .fv_prescription_review import compare_sectors
        else:
            from fv_prescription_review import compare_sectors
        preview["comparison"] = compare_sectors(result, receipt)
    return preview
