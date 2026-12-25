"""هندسة تسوية الأراضي — الشريحة الأولى: سطح التصميم وكمّيات الحفر/الردم للحقل.

Land-levelling engineering, first slice: a user-defined target surface and the
cut/fill quantities inside a field boundary, with survey-point import.

**Placement.** The engine started in ``shared/precision_agriculture/`` as an unwired
pure library. Its first production consumer is ``api/farm_economics.py``
(``estimate_earthworks_cost``, reached from ``api/routers/economics.py``), so it now
lives beside that consumer and is admitted to the sahool-platform module baseline
together with it (``earthworks_consumer_move_note`` in
``docs/architecture/platform_python_module_baseline.json``).

Pure Python (no I/O, no numpy). **No farm value is ever invented here**: every
design value (reference point, reference elevation, slopes, axis azimuth,
shrink/swell, topsoil depth) is an explicit caller input. When an optional
input is absent the output that depends on it is *omitted*, never defaulted.

Conventions (all enforced, all tested in ``tests_v9/test_earthworks_engine.py``):

* **Units** — metres, horizontally and vertically. A grid that declares any
  other unit is refused; there is no silent conversion.
* **CRS** — a projected, metric CRS written ``EPSG:<code>``. Geographic CRSs
  (EPSG:4326 and friends) and Web/Pseudo-Mercator (EPSG:3857, scale error
  grows with latitude) are refused. Without a projection library the engine
  cannot *prove* an arbitrary code is projected-metric, so it accepts only the
  verified list in :data:`PROJECTED_METRIC_EPSG` and refuses anything else as
  unverified (refuse rather than guess).
* **Vertical datum** — required, free text (``"EGM2008"``, ``"local BM-3"``).
* **Grid geometry** — ``(origin_x, origin_y)`` is the *upper-left* (north-west)
  corner of the grid. Row ``r`` runs southward, column ``c`` eastward, so the
  centre of cell ``(r, c)`` is ``(origin_x + (c + ½)·s, origin_y − (r + ½)·s)``.
* **NoData** — ``None``. NoData is NEVER treated as 0: such a cell is counted
  in the unmeasured area and contributes no volume. NaN/±inf are refused
  (map sentinels such as -9999 to ``None`` before calling).
* **Boundary membership** — a cell belongs to the field iff its *centre* lies
  inside the outer ring and outside every hole (even-odd scan-line rule; a
  centre exactly on an edge is resolved by the half-open crossing rule:
  inside on a left edge, outside on a right edge). Cells of the grid lattice
  whose centre is inside the boundary but beyond the grid extent are reported
  as unmeasured (``outside_grid``), not dropped.
* **Volumes** — prism (grid) method: for each measured member cell,
  ``d = z_existing − z_design`` at the cell centre; ``d > 0`` is cut,
  ``d < 0`` is fill, ``d == 0`` is on grade (or ``|d| <= on_grade_tolerance_m``
  when the caller states one); volume = ``|d| · s²``. Cut and
  fill are reported separately; their difference is labelled *geometric*.
* **Design plane slopes** — percent. ``main_axis_azimuth_deg`` is measured
  clockwise from grid north (+y). The cross axis points 90° clockwise from the
  main axis (to its right). A **positive slope means the design surface RISES**
  along its axis direction::

      u = (x − x0)·sin(az) + (y − y0)·cos(az)      # along main axis
      v = (x − x0)·cos(az) − (y − y0)·sin(az)      # along cross axis
      z = z0 + main_slope_pct/100 · u + cross_slope_pct/100 · v

  With ``az = 0`` the main axis is +y (north) and the cross axis +x (east).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from fractions import Fraction

from shared.precision_agriculture.rtk_survey import (
    SurveyIntakeResult,
    grid_idw,
    shared_check_points,
)

ENGINE_VERSION = "earthworks-v1"
# Every exported earthworks quantity (cut, fill, topsoil strip/respread) is a volume in m3.
QUANTITY_UNIT = "m3"

# Geographic CRSs: degrees, not metres — refused by name so the message is explicit.
GEOGRAPHIC_EPSG = frozenset({4326, 4979, 4258, 4269, 4230, 4167, 4617, 4283, 4612})
# Pseudo-Mercator: metric-looking units with latitude-dependent scale — refused.
PSEUDO_MERCATOR_EPSG = frozenset({3857, 900913, 3785, 102100})


def _verified_projected_metric() -> frozenset[int]:
    codes: set[int] = set()
    codes.update(range(32601, 32661))  # WGS 84 / UTM zones 1N–60N
    codes.update(range(32701, 32761))  # WGS 84 / UTM zones 1S–60S
    codes.update(range(25828, 25839))  # ETRS89 / UTM zones 28N–38N
    codes.update({2089, 2090})  # Yemen NGN96 / UTM zones 38N, 39N
    return frozenset(codes)


PROJECTED_METRIC_EPSG = _verified_projected_metric()

_METRE_SPELLINGS = frozenset({"m", "metre", "meter", "metres", "meters"})
_EPSG_RE = re.compile(r"^EPSG:(\d{4,6})$")
TOPSOIL_SCOPES = ("worked_cells", "measured_boundary")
# Upper bound on lattice cells under the boundary bounding box (pure-Python engine).
MAX_LATTICE_CELLS = 25_000_000


class EarthworksInputError(ValueError):
    """Refused input: the engine will not guess its way past it."""


# ----------------------------------------------------------------- validation


def _finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise EarthworksInputError(f"{name}: a finite number is required, got {value!r}")
    f = float(value)
    if not math.isfinite(f):
        raise EarthworksInputError(f"{name}: NaN/inf refused (use None for NoData)")
    return f


def _text(name: str, value: object, *, max_len: int = 256) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EarthworksInputError(f"{name}: required (non-empty text)")
    if len(value) > max_len:
        raise EarthworksInputError(f"{name}: longer than {max_len} characters")
    return value.strip()


def normalise_crs(crs: object) -> str:
    """Return ``EPSG:<code>`` for a verified projected metric CRS, else refuse."""
    text = _text("crs", crs, max_len=64).upper().replace(" ", "")
    m = _EPSG_RE.match(text)
    if not m:
        raise EarthworksInputError(
            f"crs: {crs!r} is not written EPSG:<code>; a projected metric CRS is required"
        )
    code = int(m.group(1))
    if code in GEOGRAPHIC_EPSG:
        raise EarthworksInputError(
            f"crs: EPSG:{code} is geographic (degrees); reproject to a projected metric "
            "CRS (e.g. the field's UTM zone) before computing areas and volumes"
        )
    if code in PSEUDO_MERCATOR_EPSG:
        raise EarthworksInputError(
            f"crs: EPSG:{code} is Pseudo-Mercator; its scale varies with latitude, so "
            "areas and volumes would be wrong — use the field's UTM zone"
        )
    if code not in PROJECTED_METRIC_EPSG:
        raise EarthworksInputError(
            f"crs: EPSG:{code} is not on the verified projected-metric list; refusing "
            "rather than assuming metre axes"
        )
    return f"EPSG:{code}"


def _metres(name: str, unit: object) -> str:
    text = _text(name, unit, max_len=32).lower()
    if text not in _METRE_SPELLINGS:
        raise EarthworksInputError(
            f"{name}: {unit!r} refused — the engine works in metres only and does not "
            "convert units silently"
        )
    return "m"


# ----------------------------------------------------------------- data types


@dataclass(frozen=True)
class ElevationGrid:
    """Existing ground surface as a regular grid (see module docstring for geometry).

    ``z[r][c]`` is the elevation of cell ``(r, c)`` in metres above
    ``vertical_datum``; ``None`` is NoData. ``accuracy_m`` is the stated vertical
    accuracy of the source (``None`` = not stated; it is echoed, never invented).
    ``horizontal_unit`` and ``vertical_unit`` are required declarations (no unit
    is assumed by default); anything other than metres is refused.
    """

    origin_x: float
    origin_y: float
    cell_size_m: float
    rows: int
    cols: int
    z: tuple[tuple[float | None, ...], ...]
    crs: str
    vertical_datum: str
    source: str
    accuracy_m: float | None
    horizontal_unit: str
    vertical_unit: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "crs", normalise_crs(self.crs))
        object.__setattr__(self, "vertical_datum", _text("vertical_datum", self.vertical_datum))
        object.__setattr__(self, "source", _text("source", self.source, max_len=512))
        object.__setattr__(
            self, "horizontal_unit", _metres("horizontal_unit", self.horizontal_unit)
        )
        object.__setattr__(self, "vertical_unit", _metres("vertical_unit", self.vertical_unit))
        _finite("origin_x", self.origin_x)
        _finite("origin_y", self.origin_y)
        if _finite("cell_size_m", self.cell_size_m) <= 0:
            raise EarthworksInputError("cell_size_m: must be > 0")
        for name in ("rows", "cols"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise EarthworksInputError(f"{name}: a positive integer is required")
        if self.accuracy_m is not None and _finite("accuracy_m", self.accuracy_m) < 0:
            raise EarthworksInputError("accuracy_m: must be ≥ 0 or None")
        if not isinstance(self.z, tuple) or len(self.z) != self.rows:
            raise EarthworksInputError(f"z: a tuple of exactly {self.rows} rows is required")
        for r, row in enumerate(self.z):
            if not isinstance(row, tuple) or len(row) != self.cols:
                raise EarthworksInputError(
                    f"z[{r}]: a tuple of exactly {self.cols} values is required"
                )
            for c, v in enumerate(row):
                if v is not None:
                    _finite(f"z[{r}][{c}]", v)

    def cell_centre(self, r: int, c: int) -> tuple[float, float]:
        s = self.cell_size_m
        return (self.origin_x + (c + 0.5) * s, self.origin_y - (r + 0.5) * s)

    def cell_at(self, x: float, y: float) -> tuple[int, int] | None:
        """Cell containing ``(x, y)`` (half-open: west/north edges inclusive)."""
        c = math.floor((x - self.origin_x) / self.cell_size_m)
        r = math.floor((self.origin_y - y) / self.cell_size_m)
        if 0 <= r < self.rows and 0 <= c < self.cols:
            return (r, c)
        return None


ExistingSurface = ElevationGrid

Ring = tuple[tuple[float, float], ...]


def _ring(name: str, points: Iterable[Sequence[float]]) -> Ring:
    pts = []
    for i, p in enumerate(points):
        if len(p) != 2:
            raise EarthworksInputError(f"{name}[{i}]: an (x, y) pair is required")
        pts.append((_finite(f"{name}[{i}].x", p[0]), _finite(f"{name}[{i}].y", p[1])))
    # Repeated consecutive vertices (common in GPS traces) are zero-length edges:
    # dropped, which changes no geometry; the closing duplicate likewise.
    pts = [q for i, q in enumerate(pts) if i == 0 or q != pts[i - 1]]
    while len(pts) >= 2 and pts[0] == pts[-1]:
        pts.pop()
    if len(set(pts)) < 3:
        raise EarthworksInputError(f"{name}: at least three distinct vertices are required")
    if abs(_shoelace(pts)) == 0:
        raise EarthworksInputError(f"{name}: zero-area ring refused")
    return tuple(pts)


def _shoelace(pts: Sequence[tuple[float, float]]) -> float:
    n = len(pts)
    return 0.5 * math.fsum(
        pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)
    )


def _on_segment(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> bool:
    cross = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
    if cross != 0:
        return False
    return min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def _edge_distance(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    along = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)
    along = min(1.0, max(0.0, along))
    return math.hypot(p[0] - a[0] - along * dx, p[1] - a[1] - along * dy)


def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> int:
    """Sign of the turn a→b→c (+1 left, −1 right, 0 collinear), exact near zero.

    The float determinant decides when it is clearly away from zero; otherwise it
    is recomputed exactly in rationals, so collinear/touching cases are not
    misclassified by rounding of large projected coordinates.
    """
    l1 = (b[0] - a[0]) * (c[1] - a[1])
    l2 = (b[1] - a[1]) * (c[0] - a[0])
    det = l1 - l2
    if abs(det) > 1e-9 * (abs(l1) + abs(l2)):
        return 1 if det > 0 else -1
    fa = [Fraction(v) for v in (*a, *b, *c)]
    ex = (fa[2] - fa[0]) * (fa[5] - fa[1]) - (fa[3] - fa[1]) * (fa[4] - fa[0])
    return (ex > 0) - (ex < 0)


def _within_box(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> bool:
    return min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def _segments_meet(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], d: tuple[float, float]
) -> bool:
    """True iff closed segments ab and cd share at least one point (touch, cross or overlap)."""
    o1, o2, o3, o4 = _orient(a, b, c), _orient(a, b, d), _orient(c, d, a), _orient(c, d, b)
    if o1 != o2 and o3 != o4 and 0 not in (o1, o2, o3, o4):
        return True
    return (
        (o1 == 0 and _within_box(c, a, b))
        or (o2 == 0 and _within_box(d, a, b))
        or (o3 == 0 and _within_box(a, c, d))
        or (o4 == 0 and _within_box(b, c, d))
    )


def _validate_polygon(outer: Ring, holes: tuple[Ring, ...]) -> None:
    """Refuse polygons on which the even-odd membership rule would count land wrongly.

    Enforced (O(n log n + k) sweep over edge x-extents, exact orientation tests):

    * no ring crosses or touches itself (non-adjacent edges share no point;
      adjacent edges meet only at their common vertex — no back-tracking spike);
    * no hole edge crosses or touches an outer edge (a hole may not leave the
      outer ring, nor pinch it at a point);
    * no two holes cross, touch or overlap;
    * every hole lies inside the outer ring, and no hole lies inside another.
    """
    rings = (outer, *holes)

    def label(k: int) -> str:
        return "outer" if k == 0 else f"holes[{k - 1}]"

    edges = []
    for k, ring in enumerate(rings):
        n = len(ring)
        for i in range(n):
            a, b = ring[i], ring[(i + 1) % n]
            edges.append((min(a[0], b[0]), max(a[0], b[0]), k, i, n, a, b))
    edges.sort(key=lambda e: e[0])
    for idx, (_x0, x1, k, i, n, a, b) in enumerate(edges):
        ylo, yhi = min(a[1], b[1]), max(a[1], b[1])
        for jdx in range(idx + 1, len(edges)):
            x0j, _x1j, kj, j, _nj, c, d = edges[jdx]
            if x0j > x1:
                break
            if max(c[1], d[1]) < ylo or min(c[1], d[1]) > yhi:
                continue
            if k == kj:
                if (i + 1) % n == j or (j + 1) % n == i:
                    # Adjacent edges share one vertex; they must not fold back over each other.
                    p, q, r = (a, b, d) if (i + 1) % n == j else (c, d, b)
                    dot = (q[0] - p[0]) * (r[0] - q[0]) + (q[1] - p[1]) * (r[1] - q[1])
                    if _orient(p, q, r) == 0 and dot < 0:
                        raise EarthworksInputError(
                            f"{label(k)}: ring folds back on itself at vertex {q} (spike)"
                        )
                    continue
                if _segments_meet(a, b, c, d):
                    raise EarthworksInputError(
                        f"{label(k)}: ring is self-intersecting (edge {i} meets edge {j}); "
                        "fix the digitised boundary — a self-intersecting ring has no "
                        "well-defined inside"
                    )
            elif _segments_meet(a, b, c, d):
                lo, hi = sorted((k, kj))
                if lo == 0:
                    raise EarthworksInputError(
                        f"{label(hi)}: hole edge crosses or touches the outer ring"
                    )
                raise EarthworksInputError(
                    f"{label(lo)} and {label(hi)}: holes cross, touch or overlap; merge them "
                    "into one hole"
                )
    # No edges meet any more, so each ring lies wholly inside or wholly outside another.
    for i, h in enumerate(holes):
        if not _inside_or_on(h[0], outer):
            raise EarthworksInputError(f"holes[{i}]: vertex {h[0]} lies outside the outer ring")
        for j, other in enumerate(holes):
            if i != j and _inside_or_on(h[0], other):
                raise EarthworksInputError(
                    f"holes[{i}] lies inside holes[{j}]; nested holes are refused"
                )


def _inside_or_on(p: tuple[float, float], ring: Ring) -> bool:
    n = len(ring)
    inside = False
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        if _on_segment(p, a, b):
            return True
        if (a[1] > p[1]) != (b[1] > p[1]):
            xi = a[0] + (p[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if p[0] < xi:
                inside = not inside
    return inside


@dataclass(frozen=True)
class FieldBoundary:
    """Field polygon in the grid's CRS: one outer ring and optional hole rings.

    The polygon must be valid, and this is enforced (see :func:`_validate_polygon`):
    no ring crosses or touches itself, every hole lies strictly inside the outer
    ring without touching it, and holes neither touch, overlap nor nest. Invalid
    digitising is refused rather than counted by the even-odd rule.
    """

    outer: Ring
    holes: tuple[Ring, ...]
    crs: str

    def __init__(
        self,
        outer: Iterable[Sequence[float]],
        crs: str,
        holes: Iterable[Iterable[Sequence[float]]] = (),
    ) -> None:
        o = _ring("outer", outer)
        hs = tuple(_ring(f"holes[{i}]", h) for i, h in enumerate(holes))
        _validate_polygon(o, hs)
        object.__setattr__(self, "outer", o)
        object.__setattr__(self, "holes", hs)
        object.__setattr__(self, "crs", normalise_crs(crs))

    @property
    def area_m2(self) -> float:
        return abs(_shoelace(self.outer)) - math.fsum(abs(_shoelace(h)) for h in self.holes)

    def rings(self) -> tuple[Ring, ...]:
        return (self.outer, *self.holes)

    def covers_mark(self, x: float, y: float, accuracy_m: float = 0.0) -> bool:
        """Survey marks may lie on an edge, never outside the field nor inside an exclusion.

        A mark is on an edge when it is no farther from it than its own stated accuracy: a
        projected edge and a measured mark never agree to the last digit.
        """
        if any(_edge_distance((x, y), a, b) <= accuracy_m for a, b in _edges(self)):
            return True
        return _inside_or_on((x, y), self.outer) and not any(
            _inside_or_on((x, y), hole) for hole in self.holes
        )


@dataclass(frozen=True)
class TargetPlane:
    """User-defined design plane (see module docstring for the sign convention)."""

    reference_x: float
    reference_y: float
    reference_elevation_m: float
    main_slope_pct: float
    cross_slope_pct: float
    main_axis_azimuth_deg: float
    crs: str
    vertical_datum: str

    def __post_init__(self) -> None:
        for name in (
            "reference_x",
            "reference_y",
            "reference_elevation_m",
            "main_slope_pct",
            "cross_slope_pct",
            "main_axis_azimuth_deg",
        ):
            _finite(name, getattr(self, name))
        if not 0 <= self.main_axis_azimuth_deg < 360:
            raise EarthworksInputError("main_axis_azimuth_deg: must be in [0, 360)")
        object.__setattr__(self, "crs", normalise_crs(self.crs))
        object.__setattr__(self, "vertical_datum", _text("vertical_datum", self.vertical_datum))

    def elevation_at(self, x: float, y: float) -> float:
        az = math.radians(self.main_axis_azimuth_deg)
        dx, dy = x - self.reference_x, y - self.reference_y
        u = dx * math.sin(az) + dy * math.cos(az)
        v = dx * math.cos(az) - dy * math.sin(az)
        return (
            self.reference_elevation_m
            + self.main_slope_pct / 100.0 * u
            + self.cross_slope_pct / 100.0 * v
        )


def _same_frame(surface: ElevationGrid, boundary: FieldBoundary | None, plane: TargetPlane) -> None:
    if boundary is not None and boundary.crs != surface.crs:
        raise EarthworksInputError(
            f"boundary crs {boundary.crs} differs from surface crs {surface.crs}; no implicit reprojection"
        )
    if plane.crs != surface.crs:
        raise EarthworksInputError(
            f"target plane crs {plane.crs} differs from surface crs {surface.crs}; no implicit reprojection"
        )
    if plane.vertical_datum != surface.vertical_datum:
        raise EarthworksInputError(
            f"target plane vertical datum {plane.vertical_datum!r} differs from surface "
            f"{surface.vertical_datum!r}; no implicit datum shift"
        )


# --------------------------------------------------------- boundary membership


def _edges(boundary: FieldBoundary) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    out = []
    for ring in boundary.rings():
        n = len(ring)
        out.extend((ring[i], ring[(i + 1) % n]) for i in range(n))
    return out


def _crossings(
    edges: Sequence[tuple[tuple[float, float], tuple[float, float]]], y: float
) -> list[float]:
    """Sorted x of every edge crossing the horizontal line at ``y`` (half-open in y)."""
    return sorted(
        a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
        for a, b in edges
        if (a[1] > y) != (b[1] > y)
    )


def inside_field(boundary: FieldBoundary, point: Sequence[float]) -> bool:
    """The single membership predicate: even-odd over all rings, half-open crossing rule.

    ``(x, y)`` is inside iff an odd number of crossings at ``y`` lie at or left of
    ``x`` — i.e. ``left <= x < right`` for some crossing pair, exactly the rule
    :func:`member_cells` applies to cell centres. So a point on a left edge is
    inside, on a right edge outside, on a bottom edge inside, on a top edge
    outside — for outer and hole edges alike.
    """
    x, y = _finite("point.x", point[0]), _finite("point.y", point[1])
    return sum(1 for xi in _crossings(_edges(boundary), y) if xi <= x) % 2 == 1


def member_cells(surface: ElevationGrid, boundary: FieldBoundary) -> list[tuple[int, int]]:
    """Lattice cells ``(r, c)`` whose centre is inside the boundary (scan-line, even-odd).

    Indices may fall outside ``[0, rows) × [0, cols)`` when the boundary extends
    beyond the grid: those cells exist in the lattice but carry no measurement.
    """
    s = surface.cell_size_m
    xs = [p[0] for p in boundary.outer]
    ys = [p[1] for p in boundary.outer]
    r0 = math.floor((surface.origin_y - max(ys)) / s) - 1
    r1 = math.ceil((surface.origin_y - min(ys)) / s) + 1
    c0 = math.floor((min(xs) - surface.origin_x) / s) - 1
    c1 = math.ceil((max(xs) - surface.origin_x) / s) + 1
    if (r1 - r0 + 1) * (c1 - c0 + 1) > MAX_LATTICE_CELLS:
        raise EarthworksInputError(
            f"boundary: bounding box spans more than {MAX_LATTICE_CELLS} cells at "
            f"{s:g} m; use a coarser cell size or split the field"
        )
    edges = _edges(boundary)
    out: list[tuple[int, int]] = []
    for r in range(r0, r1 + 1):
        crossings = _crossings(edges, surface.origin_y - (r + 0.5) * s)
        for k in range(0, len(crossings) - 1, 2):
            left, right = crossings[k], crossings[k + 1]
            # centre x_c inside iff left <= x_c < right (half-open crossing rule)
            c_start = math.ceil((left - surface.origin_x) / s - 0.5)
            c_stop = math.ceil((right - surface.origin_x) / s - 0.5)
            for c in range(max(c_start, c0), min(c_stop, c1 + 1)):
                out.append((r, c))
    return out


# --------------------------------------------------------------- computations


def _depth_stats(depths: list[float], cell_area: float) -> dict[str, float | None]:
    area = len(depths) * cell_area
    volume = math.fsum(depths) * cell_area
    return {
        "area_m2": area,
        "volume_m3": volume,
        "max_depth_m": max(depths) if depths else None,
        "mean_depth_m": (volume / area) if depths else None,
    }


def _optional_pct(name: str, value: float | None, *, upper: float | None) -> float | None:
    if value is None:
        return None
    f = _finite(name, value)
    if f < 0 or (upper is not None and f >= upper):
        bound = f"[0, {upper:g})" if upper is not None else "≥ 0"
        raise EarthworksInputError(f"{name}: must be in {bound}")
    return f


def _source_digest(payload: dict) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def compute_earthworks(
    surface: ElevationGrid,
    boundary: FieldBoundary,
    plane: TargetPlane,
    *,
    swell_pct: float | None = None,
    shrink_pct: float | None = None,
    topsoil_strip_depth_m: float | None = None,
    topsoil_scope: str | None = None,
    on_grade_tolerance_m: float | None = None,
    accept_partial_coverage: bool = False,
) -> dict:
    """Cut/fill quantities of ``surface`` against ``plane`` inside ``boundary``.

    Optional inputs, each omitted from the output when absent (never defaulted):

    * ``swell_pct`` — bulking of excavated soil: ``cut_loose_volume_m3 = cut × (1 + swell/100)``.
    * ``shrink_pct`` — compaction loss: ``fill_bank_volume_required_m3 = fill / (1 − shrink/100)``.
    * ``topsoil_strip_depth_m`` with ``topsoil_scope`` (``"worked_cells"`` = measured
      cells off grade, or ``"measured_boundary"`` = every measured cell in the boundary):
      strip and respread volumes = scope area × depth. Cut/fill are computed on the
      surface as surveyed; topsoil is NOT deducted from them.
    * ``on_grade_tolerance_m`` — a cell with ``|d| <= tolerance`` is on grade: it is
      left out of the cut/fill areas, volumes and depths (and of the
      ``worked_cells`` topsoil scope), and its residual volume is reported
      separately under ``within_tolerance``. Absent, on grade means ``d == 0``
      exactly, and ``on_grade_rule`` says so. It is never derived from
      ``accuracy_m``. ``net_geometric_volume_m3`` includes the residuals, so it
      does not depend on the tolerance.

    Quantity export (``quantities``): items ``{item_code, description, unit,
    quantity, source_digest, coverage_status, measured_fraction}``. An item whose
    quantity rounds to 0.000 m³ is not emitted (the BoQ model requires
    ``quantity > 0``); its code is listed in ``quantities_omitted_zero``. When
    coverage is partial (NoData or boundary beyond the grid) the measured-only
    volumes would understate the work, so the export is WITHHELD — no
    ``quantities`` key, a ``quantities_withheld`` reason instead — unless the
    caller passes ``accept_partial_coverage=True``; the items then carry
    ``coverage_status="partial_coverage"`` and the measured fraction. All other
    results are reported either way.
    """
    if not isinstance(surface, ElevationGrid):
        raise EarthworksInputError("surface: an ElevationGrid is required")
    if not isinstance(boundary, FieldBoundary):
        raise EarthworksInputError("boundary: a FieldBoundary is required")
    if not isinstance(plane, TargetPlane):
        raise EarthworksInputError(
            "plane: a TargetPlane is required (a best-fit suggestion is never applied implicitly)"
        )
    _same_frame(surface, boundary, plane)
    swell = _optional_pct("swell_pct", swell_pct, upper=None)
    shrink = _optional_pct("shrink_pct", shrink_pct, upper=100.0)
    topsoil = None
    if topsoil_strip_depth_m is not None:
        topsoil = _finite("topsoil_strip_depth_m", topsoil_strip_depth_m)
        if topsoil <= 0:
            raise EarthworksInputError("topsoil_strip_depth_m: must be > 0 when given")
        if topsoil_scope not in TOPSOIL_SCOPES:
            raise EarthworksInputError(
                f"topsoil_scope: required with topsoil_strip_depth_m, one of {TOPSOIL_SCOPES}"
            )
    elif topsoil_scope is not None:
        raise EarthworksInputError("topsoil_scope: given without topsoil_strip_depth_m")
    tol = None
    if on_grade_tolerance_m is not None:
        tol = _finite("on_grade_tolerance_m", on_grade_tolerance_m)
        if tol < 0:
            raise EarthworksInputError("on_grade_tolerance_m: must be ≥ 0 when given")
    if not isinstance(accept_partial_coverage, bool):
        raise EarthworksInputError("accept_partial_coverage: True or False is required")

    cells = member_cells(surface, boundary)
    if not cells:
        raise EarthworksInputError("boundary: contains no cell centre of the grid lattice")
    cell_area = surface.cell_size_m**2
    cut: list[float] = []
    fill: list[float] = []
    within_cut: list[float] = []
    within_fill: list[float] = []
    on_grade = nodata = outside = 0
    for r, c in cells:
        if not (0 <= r < surface.rows and 0 <= c < surface.cols):
            outside += 1
            continue
        z = surface.z[r][c]
        if z is None:  # NoData: unmeasured, never 0
            nodata += 1
            continue
        d = z - plane.elevation_at(*surface.cell_centre(r, c))
        if d == 0 or (tol is not None and abs(d) <= tol):
            on_grade += 1
            (within_cut if d > 0 else within_fill).append(abs(d))
        elif d > 0:
            cut.append(d)
        else:
            fill.append(-d)
    measured = len(cut) + len(fill) + on_grade
    cut_stats = _depth_stats(cut, cell_area)
    fill_stats = _depth_stats(fill, cell_area)
    inside_area = len(cells) * cell_area

    inputs = {
        "engine": ENGINE_VERSION,
        "surface": asdict(surface),
        "boundary": {"outer": boundary.outer, "holes": boundary.holes, "crs": boundary.crs},
        "plane": asdict(plane),
        "options": {
            "swell_pct": swell,
            "shrink_pct": shrink,
            "topsoil_strip_depth_m": topsoil,
            "topsoil_scope": topsoil_scope,
            "on_grade_tolerance_m": tol,
            "accept_partial_coverage": accept_partial_coverage,
        },
    }
    digest = _source_digest(inputs)

    result: dict = {
        "engine": ENGINE_VERSION,
        "crs": surface.crs,
        "vertical_datum": surface.vertical_datum,
        "units": {"length": "m", "area": "m2", "volume": "m3"},
        "surface_source": surface.source,
        "surface_accuracy_m": surface.accuracy_m,
        "cell_size_m": surface.cell_size_m,
        "cell_area_m2": cell_area,
        "membership_rule": "cell_centre_even_odd",
        "volume_method": "grid_prism",
        "boundary": {
            "polygon_area_m2": boundary.area_m2,
            "holes": len(boundary.holes),
            "cells_inside": len(cells),
            "cell_area_inside_m2": inside_area,
        },
        "coverage": {
            "measured_area_m2": measured * cell_area,
            "unmeasured_area_m2": (nodata + outside) * cell_area,
            "unmeasured_nodata_area_m2": nodata * cell_area,
            "unmeasured_outside_grid_area_m2": outside * cell_area,
            "measured_fraction": measured / len(cells),
        },
        "status": "complete" if nodata + outside == 0 else "partial_coverage",
        "cut": cut_stats,
        "fill": fill_stats,
        "on_grade_area_m2": on_grade * cell_area,
        "on_grade_rule": (
            {"tolerance_m": None, "rule": "d == 0 exactly (no on_grade_tolerance_m given)"}
            if tol is None
            else {"tolerance_m": tol, "rule": "|d| <= tolerance_m"}
        ),
        "net_geometric_volume_m3": (
            cut_stats["volume_m3"]
            + math.fsum(within_cut) * cell_area
            - fill_stats["volume_m3"]
            - math.fsum(within_fill) * cell_area
        ),
        "source_digest": digest,
    }
    if result["status"] == "partial_coverage":
        result["coverage_note"] = (
            "volumes cover the measured area only; unmeasured cells are not extrapolated"
        )
    if tol is not None:
        result["within_tolerance"] = {
            "area_m2": on_grade * cell_area,
            "residual_cut_volume_m3": math.fsum(within_cut) * cell_area,
            "residual_fill_volume_m3": math.fsum(within_fill) * cell_area,
            "note": "on-grade cells within the stated tolerance; not in cut/fill quantities",
        }
    if swell is not None:
        result["cut_loose_volume_m3"] = cut_stats["volume_m3"] * (1 + swell / 100.0)
    if shrink is not None:
        result["fill_bank_volume_required_m3"] = fill_stats["volume_m3"] / (1 - shrink / 100.0)

    items = [
        {
            "item_code": "EW-CUT",
            "description": "Excavation (cut) to design plane, in-situ (bank) geometric volume",
            "unit": QUANTITY_UNIT,
            "quantity": round(cut_stats["volume_m3"], 3),
            "source_digest": digest,
        },
        {
            "item_code": "EW-FILL",
            "description": "Fill to design plane, compacted-in-place geometric volume",
            "unit": QUANTITY_UNIT,
            "quantity": round(fill_stats["volume_m3"], 3),
            "source_digest": digest,
        },
    ]
    if topsoil is not None:
        scope_area = (
            (len(cut) + len(fill)) * cell_area
            if topsoil_scope == "worked_cells"
            else measured * cell_area
        )
        topsoil_volume = scope_area * topsoil
        result["topsoil"] = {
            "strip_depth_m": topsoil,
            "scope": topsoil_scope,
            "area_m2": scope_area,
            "strip_volume_m3": topsoil_volume,
            "respread_volume_m3": topsoil_volume,
            "note": "cut/fill computed on the surveyed surface; topsoil not deducted",
        }
        items.append(
            {
                "item_code": "EW-TOPSOIL-STRIP",
                "description": f"Strip topsoil {topsoil:g} m deep over {topsoil_scope}",
                "unit": QUANTITY_UNIT,
                "quantity": round(topsoil_volume, 3),
                "source_digest": digest,
            }
        )
        items.append(
            {
                "item_code": "EW-TOPSOIL-RESPREAD",
                "description": f"Respread stockpiled topsoil {topsoil:g} m over {topsoil_scope}",
                "unit": QUANTITY_UNIT,
                "quantity": round(topsoil_volume, 3),
                "source_digest": digest,
            }
        )
    coverage = result["coverage"]
    exported, omitted_zero = [], []
    for item in items:
        if item["quantity"] <= 0:
            omitted_zero.append(item["item_code"])
            continue
        item["coverage_status"] = result["status"]
        item["measured_fraction"] = coverage["measured_fraction"]
        exported.append(item)
    if result["status"] != "complete" and not accept_partial_coverage:
        result["quantities_withheld"] = {
            "reason": "partial_coverage",
            "measured_fraction": coverage["measured_fraction"],
            "unmeasured_area_m2": coverage["unmeasured_area_m2"],
            "note": (
                "measured-only volumes would understate the work; complete the survey or "
                "pass accept_partial_coverage=True to export them flagged as partial"
            ),
        }
        return result
    result["quantities"] = exported
    result["quantities_omitted_zero"] = omitted_zero
    return result


def cross_section(
    surface: ElevationGrid,
    plane: TargetPlane,
    start: Sequence[float],
    end: Sequence[float],
    station_interval_m: float,
    boundary: FieldBoundary | None = None,
) -> list[dict]:
    """Existing vs design elevations at stations along ``start → end``.

    Stations are at 0, interval, 2·interval, … and always at the end point.
    ``existing_m`` is the value of the grid cell containing the station
    (consistent with the prism volume method); ``None`` when the station is
    on NoData or beyond the grid. ``cut_fill_m = existing − design``
    (positive = cut), omitted (``None``) when ``existing_m`` is ``None``.
    ``inside_boundary`` uses :func:`inside_field`, the same half-open rule as the
    volume membership, so a station on an edge is classified as a cell centre
    there would be.
    """
    _same_frame(surface, boundary, plane)
    x0, y0 = _finite("start.x", start[0]), _finite("start.y", start[1])
    x1, y1 = _finite("end.x", end[0]), _finite("end.y", end[1])
    step = _finite("station_interval_m", station_interval_m)
    if step <= 0:
        raise EarthworksInputError("station_interval_m: must be > 0")
    length = math.hypot(x1 - x0, y1 - y0)
    if length == 0:
        raise EarthworksInputError("cross_section: start and end coincide")
    n = int(math.floor(length / step + 1e-9))
    if n > 100_000:
        raise EarthworksInputError("cross_section: more than 100000 stations")
    chainages = [k * step for k in range(n + 1)]
    if length - chainages[-1] > 1e-9:
        chainages.append(length)
    out = []
    for ch in chainages:
        t = ch / length
        x, y = x0 + t * (x1 - x0), y0 + t * (y1 - y0)
        cell = surface.cell_at(x, y)
        existing = surface.z[cell[0]][cell[1]] if cell is not None else None
        design = plane.elevation_at(x, y)
        row = {
            "station_m": ch,
            "x": x,
            "y": y,
            "existing_m": existing,
            "design_m": design,
            "cut_fill_m": (existing - design) if existing is not None else None,
        }
        if boundary is not None:
            row["inside_boundary"] = inside_field(boundary, (x, y))
        out.append(row)
    return out


# ------------------------------------------------- optional best-fit suggestion


@dataclass(frozen=True)
class PlaneSuggestion:
    """A least-squares plane offered as a SUGGESTED input — never applied.

    No function in this module accepts a ``PlaneSuggestion``; the user must
    construct a :class:`TargetPlane` explicitly from whatever values they adopt.
    """

    reference_x: float
    reference_y: float
    reference_elevation_m: float
    main_slope_pct: float
    cross_slope_pct: float
    main_axis_azimuth_deg: float
    cells_used: int
    rms_residual_m: float
    status: str = "suggestion_only"


def _solve3(a: list[list[float]], b: list[float]) -> list[float]:
    m = [row[:] + [rhs] for row, rhs in zip(a, b, strict=True)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda i: abs(m[i][col]))
        if abs(m[piv][col]) < 1e-12:
            raise EarthworksInputError("best fit: measured cells are collinear; plane undetermined")
        m[col], m[piv] = m[piv], m[col]
        for i in range(3):
            if i != col:
                f = m[i][col] / m[col][col]
                m[i] = [vi - f * vc for vi, vc in zip(m[i], m[col], strict=True)]
    return [m[i][3] / m[i][i] for i in range(3)]


def suggest_best_fit_plane(
    surface: ElevationGrid,
    boundary: FieldBoundary,
    *,
    main_axis_azimuth_deg: float,
    reference_x: float,
    reference_y: float,
) -> PlaneSuggestion:
    """Least-squares plane through measured member cells, expressed in the user's axes.

    The axis azimuth and reference point are explicit inputs; the output is a
    suggestion for the user to review, not a design.
    """
    if boundary.crs != surface.crs:
        raise EarthworksInputError("boundary crs differs from surface crs")
    az_deg = _finite("main_axis_azimuth_deg", main_axis_azimuth_deg)
    if not 0 <= az_deg < 360:
        raise EarthworksInputError("main_axis_azimuth_deg: must be in [0, 360)")
    rx, ry = _finite("reference_x", reference_x), _finite("reference_y", reference_y)
    pts = []
    for r, c in member_cells(surface, boundary):
        if 0 <= r < surface.rows and 0 <= c < surface.cols and surface.z[r][c] is not None:
            x, y = surface.cell_centre(r, c)
            pts.append((x - rx, y - ry, float(surface.z[r][c])))
    if len(pts) < 3:
        raise EarthworksInputError("best fit: fewer than three measured cells inside the boundary")
    sx = math.fsum(p[0] for p in pts)
    sy = math.fsum(p[1] for p in pts)
    sxx = math.fsum(p[0] * p[0] for p in pts)
    syy = math.fsum(p[1] * p[1] for p in pts)
    sxy = math.fsum(p[0] * p[1] for p in pts)
    sz = math.fsum(p[2] for p in pts)
    sxz = math.fsum(p[0] * p[2] for p in pts)
    syz = math.fsum(p[1] * p[2] for p in pts)
    a0, gx, gy = _solve3([[len(pts), sx, sy], [sx, sxx, sxy], [sy, sxy, syy]], [sz, sxz, syz])
    rms = math.sqrt(math.fsum((p[2] - (a0 + gx * p[0] + gy * p[1])) ** 2 for p in pts) / len(pts))
    az = math.radians(az_deg)
    return PlaneSuggestion(
        reference_x=rx,
        reference_y=ry,
        reference_elevation_m=a0,
        main_slope_pct=100.0 * (gx * math.sin(az) + gy * math.cos(az)),
        cross_slope_pct=100.0 * (gx * math.cos(az) - gy * math.sin(az)),
        main_axis_azimuth_deg=az_deg,
        cells_used=len(pts),
        rms_residual_m=rms,
    )


# ---------------------------------------------------------- survey-point import


@dataclass(frozen=True)
class SurveyPoint:
    point_id: str
    x: float
    y: float
    z: float


_COLUMN_ALIASES = {
    "point_id": ("point_id", "id", "name", "pt"),
    "x": ("x", "easting", "e"),
    "y": ("y", "northing", "n"),
    "z": ("z", "elevation", "elev", "h"),
}


def parse_survey_points_csv(text: str, *, max_points: int = 1_000_000) -> list[SurveyPoint]:
    """Parse a saved survey/RTK export (comma-separated, header row required).

    Header names are matched case-insensitively against
    ``point_id|id|name|pt``, ``x|easting|e``, ``y|northing|n``,
    ``z|elevation|elev|h``. Extra columns are ignored. Coordinates must already
    be in the projected CRS and metres of the grid they will feed. Rows with a
    missing/non-finite value or a duplicate id are refused (with line number),
    not skipped.
    """
    if not isinstance(text, str) or not text.strip():
        raise EarthworksInputError("survey csv: empty input")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = next(reader)
    lowered = [h.strip().lower() for h in header]
    index: dict[str, int] = {}
    for key, aliases in _COLUMN_ALIASES.items():
        hits = [i for i, h in enumerate(lowered) if h in aliases]
        if len(hits) != 1:
            raise EarthworksInputError(
                f"survey csv: header needs exactly one {key} column (one of {aliases}), got {header}"
            )
        index[key] = hits[0]
    points: list[SurveyPoint] = []
    seen: set[str] = set()
    for line_no, row in enumerate(reader, start=2):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) < len(header):
            raise EarthworksInputError(
                f"survey csv line {line_no}: {len(row)} columns, header has {len(header)}"
            )
        pid = row[index["point_id"]].strip()
        if not pid:
            raise EarthworksInputError(f"survey csv line {line_no}: empty point id")
        if pid in seen:
            raise EarthworksInputError(f"survey csv line {line_no}: duplicate point id {pid!r}")
        seen.add(pid)
        vals = {}
        for key in ("x", "y", "z"):
            raw = row[index[key]].strip()
            try:
                v = float(raw)
            except ValueError:
                raise EarthworksInputError(
                    f"survey csv line {line_no}: {key}={raw!r} is not a number"
                ) from None
            if not math.isfinite(v):
                raise EarthworksInputError(f"survey csv line {line_no}: {key} is not finite")
            vals[key] = v
        points.append(SurveyPoint(pid, vals["x"], vals["y"], vals["z"]))
        if len(points) > max_points:
            raise EarthworksInputError(f"survey csv: more than {max_points} points")
    if not points:
        raise EarthworksInputError("survey csv: no data rows")
    return points


def grid_from_survey_points(
    points: Sequence[SurveyPoint],
    *,
    origin_x: float,
    origin_y: float,
    cell_size_m: float,
    rows: int,
    cols: int,
    crs: str,
    vertical_datum: str,
    source: str,
    accuracy_m: float | None,
    horizontal_unit: str,
    vertical_unit: str,
) -> dict:
    """Bin survey points into an :class:`ElevationGrid` — no interpolation.

    Each cell takes the arithmetic mean of the points that fall in it
    (half-open cells: west/north edges inclusive). A cell with no point is
    NoData (``None``); nothing is interpolated or extrapolated. Points beyond
    the grid extent are counted and reported, not dropped silently.
    """
    probe = ElevationGrid(
        origin_x=origin_x,
        origin_y=origin_y,
        cell_size_m=cell_size_m,
        rows=rows,
        cols=cols,
        z=tuple((None,) * cols for _ in range(rows)),
        crs=crs,
        vertical_datum=vertical_datum,
        source=source,
        accuracy_m=accuracy_m,
        horizontal_unit=horizontal_unit,
        vertical_unit=vertical_unit,
    )
    if not points:
        raise EarthworksInputError("survey points: none given")
    buckets: dict[tuple[int, int], list[float]] = {}
    outside = 0
    for p in points:
        if not isinstance(p, SurveyPoint):
            raise EarthworksInputError("survey points: SurveyPoint items are required")
        cell = probe.cell_at(_finite("x", p.x), _finite("y", p.y))
        if cell is None:
            outside += 1
            continue
        buckets.setdefault(cell, []).append(_finite("z", p.z))
    z = tuple(
        tuple(
            (math.fsum(buckets[(r, c)]) / len(buckets[(r, c)])) if (r, c) in buckets else None
            for c in range(cols)
        )
        for r in range(rows)
    )
    grid = ElevationGrid(
        origin_x=origin_x,
        origin_y=origin_y,
        cell_size_m=cell_size_m,
        rows=rows,
        cols=cols,
        z=z,
        crs=crs,
        vertical_datum=vertical_datum,
        source=source,
        accuracy_m=accuracy_m,
        horizontal_unit=horizontal_unit,
        vertical_unit=vertical_unit,
    )
    spreads = [max(v) - min(v) for v in buckets.values()]
    return {
        "grid": grid,
        "points_total": len(points),
        "points_used": len(points) - outside,
        "points_outside_grid": outside,
        "cells_with_points": len(buckets),
        "cells_without_points": rows * cols - len(buckets),
        "max_points_per_cell": max((len(v) for v in buckets.values()), default=0),
        "max_within_cell_range_m": max(spreads, default=None),
        "method": "cell_mean_no_interpolation",
    }


def _vertical_check(
    survey: SurveyIntakeResult,
    checks: SurveyIntakeResult,
    surface: ElevationGrid,
    boundary: FieldBoundary,
    grid_digest: str,
    design_digest: str,
) -> dict:
    """Assess the actual cell surface, without using checks to interpolate it."""
    if (
        not isinstance(checks, SurveyIntakeResult)
        or not checks.ok
        or checks.rejected
        or not checks.accepted
        or checks.crs != survey.crs
        or checks.vertical_datum != survey.vertical_datum
    ):
        raise EarthworksInputError("check survey must be complete and in the survey frame")
    if shared_check_points(survey, checks):
        raise EarthworksInputError("check points must be separate from interpolation samples")
    errors = []
    for point in checks.accepted:
        if not inside_field(boundary, (point.x, point.y)):
            raise EarthworksInputError("check point outside field")
        cell = surface.cell_at(point.x, point.y)
        if cell is None or not inside_field(boundary, surface.cell_centre(*cell)):
            continue
        z = surface.z[cell[0]][cell[1]]
        if z is not None:
            errors.append(z - point.z)
    n = len(errors)
    missing = len(checks.accepted) - n
    evidence = {
        "method": "held_out_containing_cell_vertical_v1",
        "grid_digest": grid_digest,
        "design_digest": design_digest,
        "check_points_digest": checks.digest,
        "flagged_checks_included": len(checks.outliers),
        "evaluated": n,
        "nodata": missing,
        "rmse_m": None if missing else math.hypot(*errors) / math.sqrt(n),
        "bias_grid_minus_check_m": None if missing else math.fsum(errors) / n,
    }
    return {**evidence, "digest": _source_digest(evidence)}


def compute_earthworks_from_rtk(
    survey: SurveyIntakeResult,
    boundary: FieldBoundary,
    plane: TargetPlane,
    *,
    cell_size_m: float,
    search_radius_m: float,
    extent: tuple[float, float, float, float] | None = None,
    exclude_flagged_outliers: bool = False,
    min_points_per_cell: int = 1,
    on_grade_tolerance_m: float | None = None,
    check_survey: SurveyIntakeResult | None = None,
    swell_pct: float | None = None,
    shrink_pct: float | None = None,
    topsoil_strip_depth_m: float | None = None,
    topsoil_scope: str | None = None,
    section: dict | None = None,
    report_point_distance: bool = False,
) -> dict:
    """Consume the validated RTK intake directly in the earthworks engine.

    IDW publishes a south-west corner and northward rows; earthworks requires
    a north-west corner and southward rows. Reverse the rows and shift the
    origin by the full grid height, without moving cell centres or changing z.
    The intersection of the two engines' verified CRS sets is enforced by the
    earthworks validator; there is no implicit reprojection or datum shift.

    Point accuracy is not an accuracy assessment of the interpolated surface.
    The surface therefore has no asserted accuracy. Its source is the digest
    of the actual IDW grid, which binds the accepted points and interpolation
    settings. This is a design estimate, not a local approval or a survey
    accuracy certificate. Partial coverage never exports costable quantities.
    """
    if not isinstance(survey, SurveyIntakeResult) or not survey.ok:
        raise EarthworksInputError("a validated RTK survey is required")
    crs = normalise_crs(survey.crs)
    if boundary.crs != crs or plane.crs != crs:
        raise EarthworksInputError("RTK, boundary and target plane CRS must agree")
    if plane.vertical_datum != survey.vertical_datum:
        raise EarthworksInputError("RTK and target plane vertical datum must agree")

    grid = grid_idw(
        survey,
        cell_size_m=cell_size_m,
        search_radius_m=search_radius_m,
        extent=extent,
        exclude_flagged_outliers=exclude_flagged_outliers,
        min_points_per_cell=min_points_per_cell,
    )
    if grid["origin_corner"] != "south_west" or grid["row_axis"] != "north":
        raise EarthworksInputError("unsupported RTK grid orientation")
    surface = ElevationGrid(
        origin_x=grid["origin_x"],
        origin_y=grid["origin_y"] + grid["rows"] * grid["cell_size_m"],
        cell_size_m=grid["cell_size_m"],
        rows=grid["rows"],
        cols=grid["cols"],
        z=tuple(tuple(row) for row in reversed(grid["z"])),
        crs=crs,
        vertical_datum=grid["vertical_datum"],
        source=f"rtk:idw:{grid['digest']}",
        accuracy_m=None,
        horizontal_unit="m",
        vertical_unit="m",
    )
    result = compute_earthworks(
        surface,
        boundary,
        plane,
        on_grade_tolerance_m=on_grade_tolerance_m,
        swell_pct=swell_pct,
        shrink_pct=shrink_pct,
        topsoil_strip_depth_m=topsoil_strip_depth_m,
        topsoil_scope=topsoil_scope,
    )
    if section is not None:
        from shared.farmland_gis import section_report

        result["sections"] = section_report(
            revision=result["source_digest"],
            surface=surface,
            plane=plane,
            boundary=boundary,
            cross_section=cross_section,
            **section,
        )
    if check_survey is not None:
        # Distinct point IDs and locations do not prove independent field acquisition.
        # Report sample errors separately; never change volumes or assert accuracy.
        result["vertical_check"] = _vertical_check(
            survey, check_survey, surface, boundary, grid["digest"], result["source_digest"]
        )
    result["rtk_grid_provenance"] = {
        "basis": "interpolated_survey_design_estimate",
        "grid_digest": grid["digest"],
        "points_digest": grid["points_digest"],
        "points_used": grid["points_used"],
        "excluded_outlier_ids": grid["excluded_outlier_ids"],
        "rejected_point_count": len(survey.rejected),
        "origin_corner": "north_west",
        "row_axis": "south",
        "interpolation_method": grid["method"],
        "search_radius_m": grid["search_radius_m"],
        "min_points_per_cell": grid["min_points_per_cell"],
        "grid_accuracy_verified": False,
    }
    if report_point_distance:
        # "Measured" only says that a point lies within the search radius the caller chose.
        excluded = set(grid["excluded_outlier_ids"])
        used = [(p.x, p.y) for p in survey.accepted if p.point_id not in excluded]
        result["rtk_grid_provenance"]["farthest_cell_from_point_m"] = max(
            (
                min(math.dist(surface.cell_centre(r, c), point) for point in used)
                for r, c in member_cells(surface, boundary)
                if 0 <= r < surface.rows and 0 <= c < surface.cols and surface.z[r][c] is not None
            ),
            default=None,
        )
    # QuantityItem in the existing lifecycle feasibility contract forbids extra
    # fields. Project only complete, costable design quantities; keep coverage
    # and descriptive evidence in the original result rather than silently
    # asking the caller to strip them or treating an incomplete grid as zero.
    if result["status"] == "complete":
        result["costing_quantity_items"] = [
            {
                "item_code": item["item_code"],
                "unit": item["unit"],
                "quantity": item["quantity"],
                "source_digest": item["source_digest"],
                "source_ref": "RTK IDW design estimate; accuracy and approval not verified",
            }
            for item in result["quantities"]
        ]
    return result
