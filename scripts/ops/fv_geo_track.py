"""Offline UTM field detection using a trusted registry and equipment observations.

Each registry entry describes one permitted field and season for this operation.
A switch suggestion needs three consecutive fresh fixes. An active interval is
classified separately using its whole working footprint, never a point vote.
"""

from __future__ import annotations

from math import dist

from pydantic import Field
from shapely import STRtree
from shapely.geometry import LineString, Point
from shapely.ops import unary_union

if __package__:
    from .fv_equipment import (
        _TURN,
        XY,
        Record,
        Request,
        Scope,
        _boom,
        _intervals,
        _polygon,
        _segments,
        _swath,
        _turns,
    )
    from .fv_geo import _digest
else:
    from fv_equipment import (
        _TURN,
        XY,
        Record,
        Request,
        Scope,
        _boom,
        _intervals,
        _polygon,
        _segments,
        _swath,
        _turns,
    )
    from fv_geo import _digest


class ProjectedField(Record):
    scope: Scope
    field_ring: list[XY] = Field(min_length=4)
    holes: list[list[XY]] = Field(default_factory=list)


def _classify(geometry, accuracy, fields, original):
    hits = [key for key, polygon in fields.items() if polygon.distance(geometry) <= accuracy]
    if not hits:
        return {"status": "outside", "destination": None}
    if len(hits) != 1 or fields[hits[0]].boundary.distance(geometry) <= accuracy:
        return {"status": "ambiguous", "destination": None}
    return {"status": "retain" if hits[0] == original else "move", "destination": hits[0]}


def _turned(req, track):
    """The ground the boom swept where the machine turned. Beside a corner, the outer end of the
    boom swings over ground that lies in neither of the two straight ways that meet there. The
    whole boom counts here, a closed part of it too. A turn begun just where a run ends, which the
    positions do not show, is not in it."""
    runs = {}
    for first, last, _, _, path, _, _ in _intervals(req, track):
        runs.setdefault(id(path), (path, [first.accuracy_m]))[1].append(last.accuracy_m)
    return [
        ground
        for path, accuracy in runs.values()
        for ground in _turns(path, accuracy, track.width_m, _TURN)[0]
    ]


def _pass_preview(req, track, fields, seen):
    original = req.scope.field_id
    if track.clip_m is not None:
        raise ValueError("field detection requires an unclipped pass")
    # Reuse interval validation and timing, including switches and duplicate IDs.
    segments = {
        row["sample_id"]: row["status"] for _, row in _segments(req, track, fields[original], seen)
    }
    turned = STRtree(_turned(req, track))
    positions = []
    intervals = []
    candidate = None
    count = 0
    previous = None
    for sample in track.samples:
        stale = (req.as_of - sample.observed_at).total_seconds() > req.max_age_s
        if stale or sample.accuracy_m > req.max_accuracy_m:
            decision = {"status": "unknown", "destination": None}
        else:
            decision = _classify(Point(sample.xy), sample.accuracy_m, fields, original)
        positions.append({"sample_id": sample.sample_id, **decision})
        if previous is not None:
            if (sample.observed_at - previous.observed_at).total_seconds() > req.max_gap_s:
                count = 0
            status = segments.get(previous.sample_id)
            if status:
                assignment = {"status": status, "destination": None}
                if status == "observed":
                    line = LineString([previous.xy, sample.xy])
                    near = turned.geometries.take(turned.query(line))
                    strips = unary_union(
                        [
                            _swath(line, 0, line.length, 0, line, 0, track.width_m, share)
                            for _, share, _ in _boom(track, previous)
                        ]
                        + [ground for ground in near if ground.intersection(line).length > 0]
                    )
                    assignment = _classify(
                        strips, max(previous.accuracy_m, sample.accuracy_m), fields, original
                    )
                intervals.append(
                    {"start": previous.sample_id, "end": sample.sample_id, **assignment}
                )
        dest = decision["destination"]
        count = count + 1 if dest and dest == candidate else int(bool(dest))
        candidate = dest
        previous = sample
    # Require displacement larger than the combined uncertainty of the two
    # endpoints. Repeated stationary fixes cannot establish movement.
    moving = count >= 3 and dist(track.samples[-3].xy, track.samples[-1].xy) > (
        track.samples[-3].accuracy_m + track.samples[-1].accuracy_m
    )
    return {
        "positions": positions,
        "intervals": intervals,
        "suggested_field": candidate if moving and candidate != original else None,
    }


def preview_track(*, scope, registry, request):
    expected = Scope.model_validate(scope)
    req = Request.model_validate(request)
    if req.scope != expected:
        raise ValueError("equipment scope mismatch")
    fields = {}
    snapshots = {}
    for raw in registry:
        item = ProjectedField.model_validate(raw)
        key = item.scope.field_id
        if key in fields or any(
            getattr(item.scope, k) != getattr(expected, k)
            for k in ("tenant_id", "crs", "machine_id", "operation_id")
        ):
            raise ValueError("duplicate or foreign field scope")
        if key == expected.field_id and (
            item.scope != expected or item.field_ring != req.field_ring or item.holes != req.holes
        ):
            raise ValueError("original field scope mismatch")
        fields[key] = _polygon(item.field_ring, item.holes)
        snapshots[key] = {
            "season_id": item.scope.season_id,
            "revision": item.scope.boundary_version,
            "snapshot_sha256": _digest(item.model_dump(mode="json")),
        }
    if expected.field_id not in fields:
        raise ValueError("missing original field scope")
    passes = {}
    seen = set()
    for track in req.passes:
        if track.pass_id in passes:
            raise ValueError("duplicate pass")
        passes[track.pass_id] = _pass_preview(req, track, fields, seen)
    plan = {
        "status": "preview_only",
        "scope": expected.model_dump(mode="json"),
        "fields": snapshots,
        "request_sha256": _digest(req.model_dump(mode="json")),
        "passes": passes,
    }
    return {**plan, "preview_sha256": _digest(plan)}
