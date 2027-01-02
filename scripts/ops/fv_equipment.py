"""Read-only, offline equipment analysis for one operation in one projected field.

The caller supplies an authorised scope, a field polygon and separately collected
segment measurements. Positions use a single UTM zone in metres, not lon/lat.
Each interval uses the START sample's switches, rates and interval fuel/energy.
Optional contiguous sections run from the driver's right to left along the
direction of travel, centered about the recorded antenna track. Every interval
requires all its own states. The end-only sample needs no switch details. Curved
turns must be sampled adequately. Fuel and energy belong to the ORIGINAL interval,
never to a fraction selected on the map. Optional cumulative meter readings
span a single pass, including inactive and stationary intervals. Comparisons are
exact at the supplied decimal precision, without assuming a meter tolerance. No device or identity is authenticated
by this local calculation, and nothing is booked, approved or dispatched.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from datetime import UTC, date
from decimal import Decimal
from math import fsum, isclose
from typing import Annotated, Literal

import numpy as np
from core.isoxml_vrt import _VENDOR_UNITS, MachineProfile, ProductProfile
from core.machinery_as_applied import PassCoverage, verify_machinery_as_applied
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator
from shapely.geometry import LineString, Point, Polygon, mapping, shape
from shapely.ops import polygonize, substring, unary_union
from shapely.strtree import STRtree

Name = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^\S+$")]
Metric = Annotated[float, Field(strict=True, ge=0, le=1e10, allow_inf_nan=False)]
Positive = Annotated[float, Field(strict=True, gt=0, le=1e10, allow_inf_nan=False)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
XY = tuple[Annotated[Metric, Field(ge=100000, le=900000)], Annotated[Metric, Field(le=10000000)]]


# Radians within the machine's own width. On a curve the outer end of the boom travels further than
# the inner one for the same output: at this angle it lays 5 % less there, and 5 % more inside.
_TURN = 0.05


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
    depth_cm: Metric | None = None
    speed_m_s: Metric | None = None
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


class TaskEvent(Record):
    task_id: Name
    state: Literal["started", "interrupted", "resumed", "completed", "aborted"]
    observed_at: AwareDatetime


class Receipt(Record):
    task_events: list[TaskEvent] | None = Field(default=None, min_length=1, max_length=10000)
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


class OperatingRange(Record):
    minimum: Metric
    maximum: Positive

    @model_validator(mode="after")
    def check_range(self):
        if self.minimum > self.maximum:
            raise ValueError("inverted operating range")
        return self


class Request(Record):
    depth_cm: OperatingRange | None = None
    speed_m_s: OperatingRange | None = None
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
    if any(section.width_m < 0.001 for section in layout):
        raise ValueError("unresolvable section width")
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


def _intervals(req, track):
    """Every active interval of a pass: its samples, its line, where along the pass it begins, the
    unbroken run of recorded work it belongs to, where that run begins, and why it is no record."""
    station, stood = 0.0, 0
    runs = []
    for i, (first, last) in enumerate(zip(track.samples[:-1], track.samples[1:], strict=True)):
        dt = (last.observed_at - first.observed_at).total_seconds()
        if dt <= 0:
            raise ValueError("timestamps must increase")
        line = LineString([first.xy, last.xy])
        begin, station = station, station + line.length
        if not first.active:
            stood = i + 1
            runs.append((station, []))
            continue
        # Since when the machine has not left the place that its positions are sure of.
        while stood <= i and not _same_place(track.samples[stood], last):
            stood += 1
        standing = (last.observed_at - track.samples[stood].observed_at).total_seconds()
        hole = None
        if dt > req.max_gap_s or max(first.accuracy_m, last.accuracy_m) > req.max_accuracy_m:
            hole = "gap_or_inaccurate"
        elif standing > req.max_gap_s:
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


def _same_place(a, b):
    return Point(a.xy).distance(Point(b.xy)) <= max(a.accuracy_m, b.accuracy_m)


def _turns(path, accuracy, width, limit):
    """Where a run turns: the ground its boom covered there. The two ends of a boom do not treat
    a curve alike, and in a corner its inner end goes back over ground already treated. What each
    part of such ground received does not follow from one rate and the positions.

    ``limit`` is the bend, within the machine's own width, whose effect at the ends of the boom is
    as large as the tolerance. Positions sure to their ``accuracy`` bend a straight line too, the
    more the shorter it is looked at: what they explain is no turn, and is looked at over a longer
    way. Each position counts by its own accuracy, so that a poor one hides no turn.

    Also what a turn begun at either end may have swung over unseen: the ground, and how much."""
    xy = np.asarray(path.coords)
    moved = np.concatenate([[True], np.any(np.diff(xy, axis=0) != 0, axis=1)])
    xy, weight = xy[moved], 1 / np.maximum(np.asarray(accuracy)[moved], 0.01) ** 2
    if len(xy) < 3:
        ends = [Point(end).buffer(width / 2) for end in xy[[0, -1]]]
        return [], [(end, width**2 / 4) for end in ends]
    at = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(xy, axis=0).T))])
    turning, reach = np.zeros(len(at), dtype=bool), width / 2
    for _ in range(6):
        angles, unsure, apart = _bends(xy, at, weight, reach)
        least = limit * np.maximum(1.0, 2 * apart / width)
        turning |= (angles > least) & (angles > 4 * unsure)
        inner = (at >= 0.9 * reach) & (at <= at[-1] - 0.9 * reach)
        if not np.any(inner & (4 * unsure > least)):
            break
        reach *= 2
    grounds = []
    for i in np.flatnonzero(turning):
        before, after = min(width, at[i] - at[i - 1]) / 2, min(width, at[i + 1] - at[i]) / 2
        # Within the two steps that meet here: cut from them, not from a path of thousands.
        here = at[i] - at[i - 1]
        part = substring(LineString(xy[i - 1 : i + 2]), here - before, here + after)
        grounds.append(part.buffer(width / 2, cap_style=2))
    unseen = []
    for run in ((xy, at, weight), (xy[::-1], at[-1] - at[::-1], weight[::-1])):
        swung, hidden = _swung_end(*run, width, limit)
        grounds += swung
        unseen += hidden
    return grounds, unseen


def _bends(xy, at, weight, reach):
    """At every position but the two ends: by how much the line through the positions up to
    ``reach`` before it and the one through those after it differ in heading; how unsure that is;
    and how far apart the two lines lie."""
    middle = xy - xy.mean(axis=0)
    sums = [
        np.concatenate([[0.0], np.cumsum(weight * v)])
        for v in (np.ones_like(at), at, at * at, *middle.T, *(middle.T * at))
    ]
    place = np.arange(1, len(at) - 1)
    first = np.minimum(np.searchsorted(at, at[place] - reach - 1e-9), place - 1)
    last = np.maximum(np.searchsorted(at, at[place] + reach + 1e-9) - 1, place + 1)

    def line(lo, hi):
        n, t, tt, x, y, tx, ty = (total[hi + 1] - total[lo] for total in sums)
        spread = tt - t * t / n
        return (tx - t * x / n) / spread, (ty - t * y / n) / spread, spread, t / n

    (ax, ay, a_spread, a_at), (bx, by, b_spread, b_at) = line(first, place), line(place, last)
    angles, unsure, apart = np.zeros((3, len(at)))
    # The place itself is in both lines.
    shared = weight[place] * (at[place] - a_at) / a_spread * (at[place] - b_at) / b_spread
    angles[place] = np.abs(np.arctan2(ax * by - ay * bx, ax * bx + ay * by))
    unsure[place] = np.sqrt(1 / a_spread + 1 / b_spread - 2 * shared)
    apart[place] = b_at - a_at
    return angles, unsure, apart


def _swung_end(xy, at, weight, width, limit):
    """The ground at the end of a run that was switched off when a turn had only begun. There is no
    way after it to compare: the last positions are compared with the line of the way up to them,
    from which a steady turn departs as the square of the way. A turn that has not yet left what
    the positions are sure of cannot be seen: then how much the boom may have swung over since the
    last place from which a turn about its own inner end would show."""
    half, bend, disc = width / 2, 1.0, Point(xy[-1]).buffer(width / 2)
    for i in range(int(np.searchsorted(at, at[-1] - width / 2)), len(at) - 1):
        lo = min(int(np.searchsorted(at, at[i] - width / 2 - 1e-9)), i - 1)
        if lo < 0:
            continue
        w, t, way = weight[lo : i + 1], at[lo : i + 1], xy[lo : i + 1]
        t0, middle = w @ t / w.sum(), w @ way / w.sum()
        spread = w @ (t - t0) ** 2
        ahead = (w * (t - t0)) @ (way - middle) / spread
        if (length := np.hypot(*ahead)) == 0:
            continue
        ahead = ahead / length
        off = xy[i + 1 :] - middle
        aside = ahead[0] * off[:, 1] - ahead[1] * off[:, 0]
        square = ((at[i + 1 :] - at[i]) / (at[-1] - at[i])) ** 2
        lever = weight[i + 1 :] * square / (weight[i + 1 :] @ square**2)
        swung = lever @ aside  # how far beside the line the end lies
        unsure = np.sqrt(
            1 / (weight[i + 1 :] @ square**2)
            + lever.sum() ** 2 / w.sum()
            + (lever @ (at[i + 1 :] - t0)) ** 2 / spread
        )
        # As far as a curve at the limit departs from the line through its last half width.
        way_on = at[-1] - at[i]
        slight = limit / width * (way_on**2 + half * way_on + half**2 / 6)
        if abs(swung) <= max(3 * unsure, slight):
            if way_on**2 / width > max(3 * unsure, slight):
                bend = min(bend, way_on / half)
            continue
        # The boom swings about the end, its inner half backwards and its outer half forwards; how
        # far, the positions do not tell: a machine can turn on the spot between two of them.
        return [LineString(xy[i:]).buffer(half, cap_style=2), disc], []
    return [], [(disc, bend * half**2)]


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


def _flat(line, lo, hi, width):
    """The two ends of the boom at both places, square to this straight interval alone."""
    (x, y), (u, v) = line.coords
    east, north = (u - x) / line.length, (v - y) / line.length
    ends = []
    for at in (lo, hi):
        a, b = x + east * at, y + north * at
        dx, dy = north * width / 2, east * width / 2
        ends.append(((a + dx, b - dy), (a - dx, b + dy)))
    return ends


def _swath(line, lo, hi, begin, path, origin, width, share=(0.0, 1.0)):
    """The ground covered between two places of an interval. Neighbouring intervals share the edge
    between them, so that one pass neither overlaps itself nor leaves wedges open. ``share`` is a
    part of the boom, from the driver's right (0) to the left (1)."""
    if line.length == 0:
        return line.buffer(width / 2)
    ends = [_across(path, begin - origin + at, width) for at in (lo, hi)]
    if None in ends or not Polygon([*ends[0], *reversed(ends[1])]).is_valid:
        ends = _flat(line, lo, hi, width)
    first, last = (
        [(rx + (lx - rx) * at, ry + (ly - ry) * at) for at in share] for (rx, ry), (lx, ly) in ends
    )
    strip = Polygon([*first, *reversed(last)])
    # A step too short to have an area at these coordinates covers nothing.
    return strip if strip.is_valid else Polygon()


def _boom(track, sample):
    """The working parts of the boom from one sample on: name, share of the width, rate."""
    if not track.sections:
        return [(None, (0.0, 1.0), sample.measured_rate)]
    whole = fsum(section.width_m for section in track.sections)
    parts, right = [], 0.0
    for section in track.sections:
        left = min(1.0, right + section.width_m / whole)
        state = sample.section_states[section.section_id]
        if state.active:
            parts.append((section.section_id, (right, left), state.measured_rate))
        right = left
    return parts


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
    for first, last, line, begin, path, origin, hole in _intervals(req, track):
        lo, hi = max(0, start - begin), min(line.length, stop - begin)
        if hi < lo or (hi == lo and line.length > 0):
            continue
        source = {
            "source_interval_line": mapping(line),
            "source_interval_fuel_l": first.fuel_l,
            "source_interval_energy_kwh": first.energy_kwh,
        }
        if hole or line.length == 0:
            # A receiver that repeats its last position for a moment covers no ground and leaves no
            # hole in the record; its fuel was still used.
            yield (
                None if hole else [],
                {
                    "sample_id": first.sample_id,
                    "status": hole or "stationary",
                    "accuracy_m": max(first.accuracy_m, last.accuracy_m),
                    **source,
                },
            )
            continue
        pieces, details, outside = [], [], 0.0
        for section_id, share, rate in _boom(track, first):
            strip = _swath(line, lo, hi, begin, path, origin, track.width_m, share)
            inside = strip.intersection(boundary)
            outside += strip.difference(boundary).area
            if inside.area > 0:
                pieces.append((inside, rate))
            if section_id is not None:
                details.append(
                    {
                        "section_id": section_id,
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
                **source,
            },
        )


def _unrecorded(req, track, segments):
    """Where the machine worked, or may have, without a usable record of what it applied: gaps,
    inaccurate positions, and the active part of a pass that its clip leaves out."""
    places = []
    for pieces, row in segments:
        if pieces is None:
            line = shape(row["source_interval_line"])
            swath = line.buffer(track.width_m / 2, cap_style=2 if line.length else 1)
            places.append(swath.buffer(row["accuracy_m"]))
    if track.clip_m:
        for first, _, line, begin, path, origin, hole in _intervals(req, track):
            stop = begin + line.length
            for lo, hi in ((begin, track.clip_m[0]), (track.clip_m[1], stop)):
                lo, hi = max(lo, begin) - begin, min(hi, stop) - begin
                if hi > lo or (hole and hi == lo and line.length == 0):
                    places.extend(
                        _swath(line, lo, hi, begin, path, origin, track.width_m, share)
                        for _, share, _ in _boom(track, first)
                    )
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


def _meters_run_on(passes):
    """A counter never runs back: over all passes, one that does was reset or replaced, or two
    were given one name. The readings of the passes then do not add up, however well each pass
    agrees with its own. ``passes`` may come in any order."""
    readings = {}
    for track in passes:
        for unit, meter in track.meters.items():
            readings.setdefault((unit, meter.meter_id), []).extend(
                [
                    (track.samples[0].observed_at, meter.start),
                    (track.samples[-1].observed_at, meter.end),
                ]
            )
    for points in readings.values():
        points.sort()
        for (before, low), (after, high) in zip(points[:-1], points[1:], strict=True):
            if high < low or (before == after and high != low):
                raise ValueError("meter readings run back or differ between passes")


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
    unrecorded = []
    turns, unseen = [], []
    tolerance_pct = 100 * _TURN if req.comparison is None else req.comparison.tolerance_pct
    tracks = {}
    for track in req.passes:
        if track.pass_id in passes:
            raise ValueError("duplicate pass")
        segments = list(_segments(req, track, field, seen))
        parts = [part for pieces, _ in segments for part in pieces or ()]
        strips.extend(parts)
        unrecorded.extend(_unrecorded(req, track, segments))
        runs = {}
        for first, last, _, _, path, _, _ in _intervals(req, track):
            _, accuracy = runs.setdefault(id(path), (path, [first.accuracy_m]))
            accuracy.append(last.accuracy_m)
        for path, accuracy in runs.values():
            limit = min(_TURN, tolerance_pct / 100)
            seen_turns, hidden = _turns(path, accuracy, track.width_m, limit)
            turns += seen_turns
            unseen += hidden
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
        review = _source_review(req, track, stale)
        passes[track.pass_id] = {
            "segments": [row for _, row in segments],
            "position": position,
            "last_observation": latest.observed_at.isoformat(),
            "stale": stale,
            "faults": sorted({s.fault for s in track.samples if s.fault}),
            "covered_m2": tracks[track.pass_id].area,
            **review,
            "has_gaps": any(pieces is None for pieces, _ in segments)
            or bool(
                review["diagnostics"]["time_gap_after"] or review["diagnostics"]["poor_accuracy"]
            ),
        }
    _meters_run_on(req.passes)
    covered = unary_union([poly for poly, _ in strips])
    turned = unary_union(turns)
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
        swung = turned.intersection(area).area
        known = mean is not None and complete
        received = (
            applied / area.area if known and swung <= tolerance_pct / 100 * area.area else None
        )
        if target.wheat_seed_class is not None and (req.crop, req.operation) != ("wheat", "seed"):
            raise ValueError("wheat seed class only valid for wheat seeding")
        targets[target.zone_id] = {
            "wheat_scenario": _wheat_scenario(req, target, area.area),
            "sample_review": _phosphorus_review(req, target),
            "lab_reference_verified": False,
            "target_rate": target.rate,
            "mean_rate_over_traversals": mean,
            "mean_rate_over_zone": received,
            "difference": None if received is None else received - target.rate,
            "record_complete": complete and 0 < observed == gross,
            # Beside the ground of its turns, which is counted apart.
            "off_target_m2": None
            if not known or req.comparison is None
            else _off_target_m2(area.difference(turned), strips, target.rate, tolerance_pct),
            "turned_m2": swung,
            "turn_unseen_m2": fsum(
                much * disc.intersection(area).area / disc.area for disc, much in unseen
            ),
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
    coverage = PassCoverage(
        field_m2=field.area,
        uncovered_m2=field.difference(covered).area,
        repeated_traversal_m2=max(0.0, sum(poly.area for poly, _ in strips) - covered.area),
        track_digest=hashlib.sha256(
            req.model_dump_json(exclude={"comparison", "yield_points"}).encode()
        ).hexdigest(),
    )
    return {
        "comparison": _compare(req, targets, coverage),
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
        "uncovered_m2": coverage.uncovered_m2,
        "repeated_traversal_m2": coverage.repeated_traversal_m2,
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


def _operating_quality(req, events):
    """Only active half-open intervals. Never infer measured depth or speed from dose."""
    stamps = [event.observed_at for event in events]
    values = {"depth_cm": [], "speed_m_s": []}
    for track in req.passes:
        for first, last in zip(track.samples[:-1], track.samples[1:], strict=True):
            if not first.active:
                continue
            if events:
                idx = bisect_right(stamps, first.observed_at)
                if (
                    not idx
                    or events[idx - 1].state not in ("started", "resumed")
                    or (idx < len(stamps) and stamps[idx] < last.observed_at)
                ):
                    raise ValueError("active interval outside a running task")
            for key, samples in values.items():
                samples.append(getattr(first, key))
    report = {}
    for key, samples in values.items():
        limits = getattr(req, key)
        measured = [v for v in samples if v is not None]
        if limits is None and not measured:
            continue
        outside = (
            None
            if limits is None
            else sum(not limits.minimum <= v <= limits.maximum for v in measured)
        )
        report[key] = {
            "measured_intervals": len(measured),
            "missing_intervals": len(samples) - len(measured),
            "limits": limits.model_dump() if limits else None,
            "outside_limits": outside,
            "within_limits": False
            if outside
            else (True if measured and len(measured) == len(samples) and limits else None),
        }
    return report


def _compare(req, targets, coverage):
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
            **r.model_dump(mode="json", exclude_none=True),
            "applied_zones": rows,
            "device_identity_verified": False,
        },
        allowed_rate_variance_pct=contract.tolerance_pct,
        expected_task_id=req.scope.operation_id if r.task_events else None,
        pass_coverage=coverage,
    )
    quality = _operating_quality(req, r.task_events or [])
    allowed = {
        zid: (contract.tolerance_pct / 100 + 1e-6) * z["target_m2"] for zid, z in targets.items()
    }
    known = {zid: z for zid, z in targets.items() if z["off_target_m2"] is not None}
    uneven = {zid for zid, z in known.items() if z["off_target_m2"] > allowed[zid]}
    turned = {
        zid
        for zid, z in known.items()
        if zid not in uneven and z["off_target_m2"] + z["turned_m2"] > allowed[zid]
    }
    unseen = {
        zid
        for zid, z in known.items()
        if zid not in uneven | turned
        and z["off_target_m2"] + z["turned_m2"] + z["turn_unseen_m2"] > allowed[zid]
    }
    within = {v.zone_id: v.within_tolerance for v in result.zone_variances}
    return {
        "artifact_id": contract.artifact_id,
        "receipt_id": r.receipt_id,
        "as_applied_digest": result.as_applied_digest,
        "task": result.task,
        "operating_quality": quality,
        "pass_coverage": result.to_dict()["pass_coverage"],
        "limitations": [
            *result.limitations,
            *(f"zone_unevenly_treated:{zid}" for zid in sorted(uneven)),
            *(f"zone_treated_in_a_turn:{zid}" for zid in sorted(turned)),
            *(f"turn_at_an_end_not_visible:{zid}" for zid in sorted(unseen)),
        ],
        "outcome_eligible": False,
        # A zone without a complete record of its rate says so: null, never left out.
        "zone_rates_within_tolerance": {
            zid: False if zid in uneven else None if zid in turned else within.get(zid)
            for zid in targets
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
