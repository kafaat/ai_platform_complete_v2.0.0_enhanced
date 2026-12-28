"""Read-only, offline equipment analysis for one operation in one projected field.

The caller supplies an authorised scope, a field polygon and separately collected
segment measurements. Positions use a single UTM zone in metres, not lon/lat.
Each straight interval uses the START sample's full-width section switch, rate
and interval fuel/energy. Separate intervals are flat-ended strips, so curved
turns must be sampled adequately. Fuel and energy belong to the ORIGINAL interval,
never to a fraction selected on the map. No device or identity is authenticated
by this local calculation, and nothing is booked, approved or dispatched.
"""

from __future__ import annotations

from math import fsum
from typing import Annotated, Literal

from core.isoxml_vrt import _VENDOR_UNITS, MachineProfile, ProductProfile
from core.machinery_as_applied import verify_machinery_as_applied
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool
from shapely.geometry import LineString, Point, Polygon, mapping, shape
from shapely.ops import polygonize, substring, unary_union
from shapely.strtree import STRtree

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


class Sample(Record):
    sample_id: Name
    xy: XY
    observed_at: AwareDatetime
    accuracy_m: Metric
    active: StrictBool
    measured_rate: Metric | None = None
    fuel_l: Metric | None = None
    energy_kwh: Metric | None = None
    fault: Name | None = None


class Pass(Record):
    scope: Scope
    pass_id: Name
    unit: Name
    width_m: Positive
    samples: list[Sample] = Field(min_length=2, max_length=50000)
    clip_m: tuple[Metric, Positive] | None = None


class Target(Record):
    zone_id: Name
    ring: list[XY] = Field(min_length=4)
    rate: Metric
    lab_result_id: Name | None = None
    wheat_seed_class: Literal["low", "medium", "high"] | None = None


class Profile(Record):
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
    return "declared_match_only"


def _intervals(req, track):
    """Every active interval of a pass: its samples, its line, where along the pass it begins, the
    unbroken run of recorded work it belongs to, where that run begins, and why it is no record."""
    station, stood = 0.0, None
    runs = []
    for first, last in zip(track.samples[:-1], track.samples[1:], strict=True):
        dt = (last.observed_at - first.observed_at).total_seconds()
        if dt <= 0:
            raise ValueError("timestamps must increase")
        line = LineString([first.xy, last.xy])
        begin, station = station, station + line.length
        if not first.active:
            stood = None
            runs.append((station, []))
            continue
        stood = (stood or first.observed_at) if line.length == 0 else None
        hole = None
        if dt > req.max_gap_s or max(first.accuracy_m, last.accuracy_m) > req.max_accuracy_m:
            hole = "gap_or_inaccurate"
        elif stood and (last.observed_at - stood).total_seconds() > req.max_gap_s:
            hole = "stationary"
        if hole or not runs:
            runs.append((begin, []))
        run = runs[-1]
        run[1].append((first, last, line, begin, hole))
        if hole:
            runs.append((station, []))
    for origin, items in runs:
        if items:
            path = LineString([items[0][0].xy, *(item[1].xy for item in items)])
            for first, last, line, begin, hole in items:
                yield first, last, line, begin, path, origin, hole


def _across(path, at, width):
    """The two ends of the boom at one place of a run. Its heading is taken over the machine's own
    width: from one position to the next, two centimetres of noise swing a wide boom by a metre.
    None on a turn too tight for one heading."""
    ends = [path.interpolate(min(max(at + d, 0.0), path.length)) for d in (-width / 2, width / 2)]
    walked = min(at + width / 2, path.length) - max(at - width / 2, 0.0)
    chord = ends[0].distance(ends[1])
    if chord < 0.9 * walked or chord == 0:
        return None
    x, y = (
        (ends[1].y - ends[0].y) / chord * width / 2,
        (ends[0].x - ends[1].x) / chord * width / 2,
    )
    here = path.interpolate(at)
    return (here.x + x, here.y + y), (here.x - x, here.y - y)


def _swath(line, lo, hi, begin, path, origin, width):
    """The ground covered between two places of an interval. Neighbouring intervals share the edge
    between them, so that one pass neither overlaps itself nor leaves wedges open."""
    if line.length == 0:
        return line.buffer(width / 2)
    ends = [_across(path, begin - origin + at, width) for at in (lo, hi)]
    if None not in ends:
        shared = Polygon([ends[0][0], ends[1][0], ends[1][1], ends[0][1]])
        if shared.is_valid:
            return shared
    return substring(line, lo, hi).buffer(width / 2, cap_style=2)


def _segments(req, track, boundary, seen):
    if track.scope != req.scope or track.unit != req.unit:
        raise ValueError("pass scope or unit mismatch")
    for s in track.samples:
        if s.sample_id in seen or s.observed_at > req.as_of:
            raise ValueError("duplicate or future sample")
        seen.add(s.sample_id)
    total = LineString([s.xy for s in track.samples]).length
    start, stop = track.clip_m or (0, total)
    if not 0 <= start < stop <= total:
        raise ValueError("invalid pass clip")
    for first, last, line, begin, path, origin, hole in _intervals(req, track):
        lo, hi = max(0, start - begin), min(line.length, stop - begin)
        if hi < lo or (hi == lo and (line.length > 0 or not hole)):
            continue
        if hole:
            yield (
                None,
                {
                    "sample_id": first.sample_id,
                    "status": hole,
                    "source_interval_line": mapping(line),
                    "accuracy_m": max(first.accuracy_m, last.accuracy_m),
                },
            )
            continue
        strip = _swath(line, lo, hi, begin, path, origin, track.width_m)
        inside = strip.intersection(boundary)
        yield (
            inside,
            {
                "sample_id": first.sample_id,
                "status": "observed",
                "geometry": mapping(inside) if inside.area > 0 else None,
                "outside_m2": strip.difference(boundary).area,
                "measured_rate": first.measured_rate,
                "source_interval_line": mapping(line),
                "source_interval_fuel_l": first.fuel_l,
                "source_interval_energy_kwh": first.energy_kwh,
            },
        )


def _unrecorded(req, track, segments):
    """Where the machine worked, or may have, without a usable record of what it applied: gaps,
    inaccurate positions, and the active part of a pass that its clip leaves out."""
    places = []
    for poly, row in segments:
        if poly is None:
            line = shape(row["source_interval_line"])
            swath = line.buffer(track.width_m / 2, cap_style=2 if line.length else 1)
            places.append(swath.buffer(row["accuracy_m"]))
    if track.clip_m:
        for _, _, line, begin, path, origin, hole in _intervals(req, track):
            stop = begin + line.length
            for lo, hi in ((begin, track.clip_m[0]), (track.clip_m[1], stop)):
                lo, hi = max(lo, begin) - begin, min(hi, stop) - begin
                if hi > lo or (hole and hi == lo and line.length == 0):
                    places.append(_swath(line, lo, hi, begin, path, origin, track.width_m))
    return places


def _off_target_m2(area, strips, target, tolerance_pct):
    """How much of the zone received a rate outside the tolerance. The mean of a zone treated
    double on one half and not at all on the other is right, and no part of it is."""
    allowed = abs(target) * tolerance_pct / 100
    near = [(poly, rate) for poly, rate in strips if area.intersection(poly).area > 0]
    tree = STRtree([poly for poly, _ in near])
    edges = unary_union([area.boundary, *(poly.boundary for poly, _ in near)])
    off = 0.0
    for face in polygonize(edges):
        at = face.representative_point()
        if area.contains(at):
            received = fsum(near[i][1] for i in tree.query(at, predicate="within"))
            off += face.area if abs(received - target) > allowed + 1e-9 * abs(target) else 0.0
    return off


def analyse_equipment(data: dict) -> dict:
    """Compare measured area-weighted rates with supplied targets, retaining missingness."""
    req = Request.model_validate(data)
    ProductProfile(req.operation, req.operation, req.unit)
    field = _polygon(req.field_ring, req.holes)
    seen = set()
    passes = {}
    strips = []
    unrecorded = []
    tracks = {}
    for track in req.passes:
        if track.pass_id in passes:
            raise ValueError("duplicate pass")
        segments = list(_segments(req, track, field, seen))
        parts = [
            (poly, row["measured_rate"])
            for poly, row in segments
            if poly is not None and poly.area > 0
        ]
        strips.extend(parts)
        unrecorded.extend(_unrecorded(req, track, segments))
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
            "has_gaps": any(poly is None for poly, _ in segments),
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
        reached = covered.intersection(area).area
        # What the zone itself received: twice over is twice the rate, a strip of it is a share.
        # The mean over the traversals tells neither. Unknown wherever the record has a hole.
        complete = not any(place.intersection(area).area > 1e-6 * area.area for place in unrecorded)
        received = applied / area.area if mean is not None and complete else None
        if target.wheat_seed_class is not None and (req.crop, req.operation) != ("wheat", "seed"):
            raise ValueError("wheat seed class only valid for wheat seeding")
        targets[target.zone_id] = {
            "wheat_scenario": _wheat_scenario(req, target, area.area),
            "lab_reference_verified": False,
            "target_rate": target.rate,
            "mean_rate_over_traversals": mean,
            "mean_rate_over_zone": received,
            "difference": None if received is None else received - target.rate,
            "record_complete": complete and 0 < observed == gross,
            "off_target_m2": None
            if received is None or req.comparison is None
            else _off_target_m2(area, strips, target.rate, req.comparison.tolerance_pct),
            "covered_m2": reached,
            "uncovered_m2": max(0.0, area.area - reached),
            "repeated_m2": max(0.0, gross - reached),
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
        "field_m2": field.area,
        "covered_m2": covered.area,
        "uncovered_m2": field.difference(covered).area,
        "repeated_traversal_m2": max(0, sum(poly.area for poly, _ in strips) - covered.area),
        "yield_assignments": assignments,
        "passes": passes,
        "zones": targets,
    }


def _wheat_scenario(req, target, area_m2):
    """Keep the legacy crop-table scenario separate from the operator's supplied target."""
    if target.wheat_seed_class is None:
        return None
    from api.prescriptions import PrescriptionGenerator, ZoneCharacteristics, ZoneClass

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
        {"zone_id": zid, "unit": req.unit, "actual_rate": z["mean_rate_over_zone"]}
        for zid, z in targets.items()
        if z["mean_rate_over_zone"] is not None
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
    uneven = {
        zid
        for zid, z in targets.items()
        if z["off_target_m2"] is not None
        and z["off_target_m2"] > (contract.tolerance_pct / 100 + 1e-6) * z["target_m2"]
    }
    return {
        "artifact_id": contract.artifact_id,
        "receipt_id": r.receipt_id,
        "limitations": [
            *result.limitations,
            *(f"zone_unevenly_treated:{zid}" for zid in sorted(uneven)),
        ],
        "outcome_eligible": False,
        # A zone without a complete record of its rate says so: null, never left out.
        "zone_rates_within_tolerance": dict.fromkeys(targets)
        | {
            v["zone_id"]: v["within_tolerance"] and v["zone_id"] not in uneven
            for v in result.zone_variances
        },
    }


def preview_vri(data: dict):
    """Replay the existing governed recommendation without invoking any controller."""
    from api.canonical_vri_prescription import build_governed_vri_prescription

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
    return {"recommendation": result, "preview_only": True, "execution_allowed": False}
