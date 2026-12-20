"""Read-only, projected-field design comparisons. No command, pricing or approval authority."""

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from itertools import combinations


def _id(name):
    if not isinstance(name, str) or not name.strip() or name.strip() != name or len(name) > 160:
        raise ValueError("stable non-empty identifier required")
    return name


def _digest(payload):
    return hashlib.sha256(
        json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _report(kind, revision, inputs, results):
    data = dict(
        schema=kind + "/1",
        revision=_id(revision),
        input_digest=_digest(inputs),
        review_only=True,
        **results,
    )
    return dict(**data, digest=_digest(data))


def _metric(crs):
    # A narrow, explicitly supported subset of the earthworks owner's projected CRSs.
    if not isinstance(crs, str) or not re.fullmatch(r"EPSG:32[67](0[1-9]|[1-5][0-9]|60)", crs):
        raise ValueError("WGS84 UTM metres required")
    return crs


def section_report(
    *, revision, surface, plane, boundary, start, end, interval_m, half_width_m, cross_section
):
    """Pass the earthworks owner's cross_section callable and validated grid, plane and boundary.

    Return the centreline and perpendicular sections, retaining both NoData and membership.
    The existing elevation is sampled from the source grid, not a new field measurement.
    """
    crs = _metric(surface.crs)
    if boundary.crs != crs or plane.crs != crs or surface.vertical_datum != plane.vertical_datum:
        raise ValueError("all layers must share a frame")
    if (
        len(start) != 2
        or len(end) != 2
        or any(
            type(x) not in (int, float) or not math.isfinite(x)
            for x in (*start, *end, interval_m, half_width_m)
        )
    ):
        raise ValueError("finite coordinates and lengths required")
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if (
        min(interval_m, half_width_m, length) <= 0
        or (2 + length / interval_m) * (3 + 2 * half_width_m / interval_m) > 100000
    ):
        raise ValueError("invalid or excessive station count")
    nx, ny = -dy / length * half_width_m, dx / length * half_width_m
    profile = cross_section(surface, plane, start, end, interval_m, boundary)
    sections = []
    for row in profile:
        x, y = row["x"], row["y"]
        offsets = cross_section(
            surface, plane, (x - nx, y - ny), (x + nx, y + ny), interval_m, boundary
        )
        # Solving the intersection twice may cross a half-open grid edge by one ULP.
        # Always reuse the owner row at the centre, including its NoData and membership.
        # Decimal station steps can also land a few ULPs away from the nominal centre.
        tolerance = 4 * math.ulp(half_width_m)
        offsets = [s for s in offsets if abs(s["station_m"] - half_width_m) > tolerance]
        offsets.append({**row, "station_m": half_width_m})
        offsets.sort(key=lambda s: s["station_m"])
        sections.append(
            dict(
                chainage_m=row["station_m"],
                samples=[{**s, "offset_m": s["station_m"] - half_width_m} for s in offsets],
            )
        )
    return _report(
        "sections",
        revision,
        [asdict(surface), asdict(plane), asdict(boundary), start, end, interval_m, half_width_m],
        dict(
            crs=crs,
            vertical_datum=surface.vertical_datum,
            source=surface.source,
            accuracy_m=surface.accuracy_m,
            longitudinal=profile,
            transverse=sections,
        ),
    )


@dataclass(frozen=True)
class HaulRoute:
    cut: str
    fill: str
    distance_m: int
    capacity_m3: int


def _quantity(n):
    if type(n) is not int or not 0 <= n <= 10**9:
        raise ValueError("bounded nonnegative integer quantity required")
    return n


def mass_haul(*, revision, cut_m3, fill_m3, routes):
    """Maximise re-use, then minimise transport work over allowed routes.

    Volumes are owner-supplied whole cubic metres on one material basis.
    Distances are whole metres along approved routes. No swell, shrinkage, cost or
    environmental feasibility is inferred. Omitted edges are prohibited.
    """
    if not 1 <= len(cut_m3) <= 32 or not 1 <= len(fill_m3) <= 32 or len(routes) > 256:
        raise ValueError("invalid network size")
    # Successive shortest augmenting paths. Negative residual edges let a later
    # delivery undo a locally attractive assignment that would strand another site.
    source, sink = ("start",), ("end",)
    cap, cost = {}, {}

    def edge(a, b, q, d):
        if (a, b) in cap:
            raise ValueError("duplicate route")
        cap[a, b], cap[b, a] = _quantity(q), 0
        cost[a, b], cost[b, a] = _quantity(d), -d

    for key in (*cut_m3, *fill_m3):
        _id(key)
    for route in routes:
        if not isinstance(route, HaulRoute):
            raise ValueError("HaulRoute expected")
        _id(route.cut)
        _id(route.fill)
    for name, q in sorted(cut_m3.items()):
        edge(source, ("cut", name), q, 0)
    for name, q in sorted(fill_m3.items()):
        edge(("fill", name), sink, q, 0)
    ordered = sorted(routes, key=lambda r: (r.cut, r.fill))
    for r in ordered:
        if r.cut not in cut_m3 or r.fill not in fill_m3:
            raise ValueError("unknown site")
        edge(("cut", r.cut), ("fill", r.fill), r.capacity_m3, r.distance_m)
    while True:
        dist, parent = {source: 0}, {}
        for _ in range(len(cut_m3) + len(fill_m3) + 1):
            changed = False
            for (a, b), available in cap.items():
                if available and a in dist and dist[a] + cost[a, b] < dist.get(b, math.inf):
                    dist[b], parent[b] = dist[a] + cost[a, b], a
                    changed = True
            if not changed:
                break
        if sink not in parent:
            break
        node, path = sink, []
        while node != source:
            path.append((parent[node], node))
            node = parent[node]
        volume = min(cap[p] for p in path)
        for a, b in path:
            cap[a, b] -= volume
            cap[b, a] += volume
    moves = [dict(**asdict(r), volume_m3=cap[("fill", r.fill), ("cut", r.cut)]) for r in ordered]
    return _report(
        "mass-haul",
        revision,
        [cut_m3, fill_m3, [asdict(r) for r in ordered]],
        dict(
            moves=moves,
            reused_m3=sum(r["volume_m3"] for r in moves),
            transport_m3_m=sum(r["volume_m3"] * r["distance_m"] for r in moves),
            surplus_m3={k: cap[source, ("cut", k)] for k in cut_m3},
            unmet_m3={k: cap[("fill", k), sink] for k in fill_m3},
        ),
    )


@dataclass(frozen=True)
class Layer:
    """An owner-labelled Shapely geometry in a declared horizontal frame."""

    crs: str
    geometry: object


def compare_layouts(*, revision, field, exclusions, roads, drains, structures, alternatives):
    """Compare named pivot footprint polygons over one field and exclusion mask.

    Roads must reach the outside ring and intersect a structure for direct access.
    Drain lines are directed toward a declared outlet on the outside ring. This is
    geometry screening only. No grade, flow, legal access or road capacity inferred.
    """
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union

    crs = _metric(field.crs)

    def shape(layer, kind):
        g = layer.geometry
        if (
            layer.crs != crs
            or not isinstance(g, kind)
            or g.is_empty
            or g.has_z
            or not g.is_valid
            or not g.is_simple
            or any(not math.isfinite(v) for v in (*g.bounds, g.area, g.length))
        ):
            raise ValueError("invalid geometry or incompatible metric frame")
        return g

    boundary = shape(field, Polygon)

    def parse(layers, kind):
        if len(layers) > 128:
            raise ValueError("too many layers")
        return {_id(k): shape(v, kind) for k, v in sorted(layers.items())}

    masks = parse(exclusions, Polygon)
    excluded = unary_union(list(masks.values()))
    usable = boundary.difference(excluded)
    if usable.area <= 0:
        raise ValueError("zero usable area")
    roads = parse(roads, LineString)
    drains = parse(drains, LineString)
    structures = parse(structures, Polygon)
    if not 2 <= len(alternatives) <= 16:
        raise ValueError("provide two to sixteen alternatives")
    variants = {_id(k): parse(v, Polygon) for k, v in sorted(alternatives.items())}

    def encoded(items):
        return {k: g.wkb_hex for k, g in items.items()}

    inputs = [
        crs,
        boundary.wkb_hex,
        *map(encoded, (masks, roads, drains, structures)),
        {k: encoded(v) for k, v in variants.items()},
    ]
    issues = []
    for kind, group in (("road", roads), ("drain", drains), ("structure", structures)):
        for k, g in group.items():
            if not boundary.covers(g) or excluded.intersects(g):
                issues.append([kind, k, "outside_or_excluded"])
    for k, g in drains.items():
        if not boundary.exterior.covers(Point(g.coords[-1])):
            issues.append(["drain", k, "outlet_unconfirmed"])
    for k, g in structures.items():
        if not any(
            r.intersects(boundary.exterior)
            and r.intersects(g)
            and boundary.covers(r)
            and not r.intersects(excluded)
            for r in roads.values()
        ):
            issues.append(["structure", k, "no_direct_access"])
        for name, d in drains.items():
            if g.intersects(d):
                issues.append(["structure", k, "drain_intersection", name])
    crossings = [[r, d] for r, g in roads.items() for d, h in drains.items() if g.intersects(h)]
    results = {}
    for name, pivots in variants.items():
        if not pivots:
            raise ValueError("empty alternative")
        union = unary_union(list(pivots.values()))
        covered = union.intersection(usable).area
        results[name] = dict(
            covered_m2=covered,
            coverage_fraction=covered / usable.area,
            outside_m2=union.difference(boundary).area,
            excluded_m2=union.intersection(boundary).intersection(excluded).area,
            overlapping_pairs=[
                [a, b]
                for a, b in combinations(pivots, 2)
                if pivots[a].intersection(pivots[b]).area > 0
            ],
            duplicate_application_m2=max(
                0.0, math.fsum(g.area for g in pivots.values()) - union.area
            ),
        )
    return _report(
        "field-layout",
        revision,
        inputs,
        dict(
            crs=crs,
            usable_m2=usable.area,
            issues=issues,
            road_drain_intersections=crossings,
            alternatives=results,
        ),
    )
