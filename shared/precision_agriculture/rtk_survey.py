"""shared/precision_agriculture/rtk_survey.py — إدخال نقاط مسح RTK المحفوظة لتسوية الأراضي (Farmland wave 3).

نطاق هذه الشريحة: **ملفّات نقاط محفوظة** فقط (CSV ومجموعات نقاط GeoJSON). الاتّصال
الحيّ بالمستقبِل والتصحيحات الآنيّة مرحلةٌ لاحقة منفصلة — لا شيء منها هنا.

Scope: import of SAVED survey point files for land levelling. No live receiver
connection, no NTRIP / real-time corrections, no I/O — pure and deterministic.

Pipeline (each step is a public function):

1. ``parse_csv`` / ``parse_geojson`` — read a saved file into raw rows plus
   file-level declarations (CRS, vertical datum, base station, units). Unit
   declarations other than metres are refused unless the caller passes an explicit
   conversion factor (``unit_conversions``); nothing is converted silently.
2. ``validate_survey`` — type and check every row and return a frozen
   ``SurveyIntakeResult``: accepted points, rejected points with **named** reasons
   (``Reason``), file-level issues (``FileError``), robust outlier **flags** (flagged
   points stay in the accepted set — never dropped), summary statistics and an
   order-independent sha256 digest of the accepted set.
3. ``grid_idw`` — inverse-distance-weighted gridding with a maximum search radius to
   plain data (``z`` is rows×cols lists; ``None`` means *no data* — never 0).

Conventions (stated once, relied on by the integrator):

- All lengths are metres. Horizontal coordinates must be in a *projected metric*
  CRS; geographic, geocentric, Web-Mercator and unknown CRSs are rejected.
- ``z`` is the elevation of the surveyed ground mark (already reduced for antenna
  height) unless ``SurveyValidationConfig.z_is_antenna_phase_center`` is set, in
  which case ``antenna_height_m`` is required and subtracted.
- Thresholds in ``SurveyValidationConfig`` are configurable inputs. Their values are
  conservative **defaults**, not agronomic or geodetic facts about any given site.

This module deliberately imports nothing from any earthworks module.

Placement: ``shared/precision_agriculture/`` (beside the fertigation contract module), not
``services/sahool-platform/api/``. It has no production consumer yet (no route, no
persistence), and ``docs/architecture/platform_python_module_baseline.json`` admits a
platform module only with one — the same reason the fertigation contract lives here.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum

SCHEMA_VERSION = "rtk_survey_points/v1"
GRID_SCHEMA_VERSION = "rtk_survey_idw_grid/v1"

FIX_TYPES: tuple[str, ...] = ("rtk_fixed", "rtk_float", "dgps", "autonomous")
# Fix types that are differential against a base station and therefore must name it.
BASE_REFERENCED_FIX_TYPES: frozenset[str] = frozenset({"rtk_fixed", "rtk_float"})

# ─── Defaults (DEFAULTS — conservative, configurable; not site facts) ─────────
DEFAULT_ALLOWED_FIX_TYPES: frozenset[str] = frozenset({"rtk_fixed"})
DEFAULT_MAX_HORIZONTAL_ACCURACY_M = 0.02  # default
DEFAULT_MAX_VERTICAL_ACCURACY_M = 0.03  # default
DEFAULT_COINCIDENT_TOLERANCE_M = 0.01  # default
DEFAULT_MIN_POINTS = 3  # default
DEFAULT_OUTLIER_NEIGHBOURS = 8  # default
DEFAULT_OUTLIER_MIN_NEIGHBOURS = 5  # default
DEFAULT_OUTLIER_THRESHOLD = 3.5  # default — robust z-score (Iglewicz & Hoaglin)
DEFAULT_OUTLIER_MAD_FLOOR_M = 0.01  # default — keeps a noise-free plane from div/0
DEFAULT_MAX_GRID_CELLS = 4_000_000  # default — guards against a mistyped cell size

# Exact conversion factors a caller MAY pass explicitly in ``unit_conversions``.
# They are never applied automatically.
INTERNATIONAL_FOOT_M = 0.3048
US_SURVEY_FOOT_M = 1200.0 / 3937.0

_MAD_TO_SIGMA = 1.4826
_METRE_TOKENS = frozenset({"m", "metre", "metres", "meter", "meters"})
_Z_ROUND_DECIMALS = 6  # µm — removes float noise before digesting a grid


class Reason(str, Enum):
    """Named per-point rejection reasons."""

    MISSING_FIELD = "missing_field"
    INVALID_NUMBER = "invalid_number"
    INVALID_VALUE = "invalid_value"
    GEOMETRY_NOT_POINT = "geometry_not_point"
    UNKNOWN_FIX_TYPE = "unknown_fix_type"
    FIX_TYPE_NOT_ALLOWED = "fix_type_not_allowed"
    HORIZONTAL_ACCURACY_EXCEEDED = "horizontal_accuracy_exceeded"
    VERTICAL_ACCURACY_EXCEEDED = "vertical_accuracy_exceeded"
    INVALID_TIMESTAMP = "invalid_timestamp"
    NAIVE_TIMESTAMP = "naive_timestamp"
    CRS_MISSING = "crs_missing"
    CRS_UNKNOWN = "crs_unknown"
    CRS_NOT_PROJECTED_METRIC = "crs_not_projected_metric"
    CRS_MISMATCH = "crs_mismatch"
    VERTICAL_DATUM_MISSING = "vertical_datum_missing"
    VERTICAL_DATUM_MISMATCH = "vertical_datum_mismatch"
    BASE_STATION_MISSING = "base_station_missing"
    BASE_STATION_MISMATCH = "base_station_mismatch"
    ANTENNA_HEIGHT_MISSING = "antenna_height_missing"
    DUPLICATE_POINT_ID = "duplicate_point_id"
    COINCIDENT_POINT = "coincident_point"


class FileError(str, Enum):
    """Named file-level issues. Any of them makes ``SurveyIntakeResult.ok`` False."""

    EMPTY_FILE = "empty_file"
    MALFORMED_FILE = "malformed_file"
    NO_POINTS = "no_points"
    MISSING_REQUIRED_COLUMNS = "missing_required_columns"
    UNSUPPORTED_UNITS = "unsupported_units"
    UNIT_CONFLICT = "unit_conflict"
    CRS_INCONSISTENT = "crs_inconsistent"
    VERTICAL_DATUM_INCONSISTENT = "vertical_datum_inconsistent"
    BASE_STATION_INCONSISTENT = "base_station_inconsistent"
    INSUFFICIENT_POINTS = "insufficient_points"


@dataclass(frozen=True)
class Issue:
    """A reason code plus a human-readable detail."""

    code: Reason | FileError
    detail: str

    def to_dict(self) -> dict:
        return {"code": self.code.value, "detail": self.detail}


# ─── CRS classification ──────────────────────────────────────────────────────

_EPSG_PATTERNS = (
    re.compile(r"^EPSG\s*:{1,2}\s*(\d+)$"),
    re.compile(r"^URN:OGC:DEF:CRS:EPSG:[0-9.]*:(\d+)$"),
    re.compile(r"^HTTPS?://WWW\.OPENGIS\.NET/DEF/CRS/EPSG/[0-9.]+/(\d+)$"),
    re.compile(r"^(\d+)$"),
)

# OGC CRS84 (lon/lat WGS 84) as a URN or URL — the usual legacy GeoJSON ``crs`` form.
_CRS84_PATTERNS = (
    re.compile(r"^URN:OGC:DEF:CRS:OGC:[0-9.]*:CRS84H?$"),
    re.compile(r"^HTTPS?://WWW\.OPENGIS\.NET/DEF/CRS/OGC/[0-9.]+/CRS84H?$"),
    re.compile(r"^(OGC:)?CRS84H?$"),
)

# Geographic / geocentric CRSs (degrees or ECEF) — refused with an explicit reason.
_GEOGRAPHIC_EPSG = frozenset(
    {4326, 4979, 4978, 4258, 4937, 4269, 4167, 4230, 4163, 4164, 6318, 7789, 9057, 4019}
)
# Projected but unfit for levelling: Web/Pseudo-Mercator scale error (~3.5 % at 15°N).
_UNFIT_PROJECTED_EPSG = frozenset({3857, 900913, 3395})


def _known_projected_metric(code: int) -> bool:
    return (
        32601 <= code <= 32660  # WGS 84 / UTM north
        or 32701 <= code <= 32760  # WGS 84 / UTM south
        or 25828 <= code <= 25838  # ETRS89 / UTM
        or 26901 <= code <= 26923  # NAD83 / UTM
        or code in (2089, 2090)  # Yemen NGN96 / UTM zones 38N, 39N
    )


def normalize_crs(value: object) -> str | None:
    """Normalise a CRS label to ``EPSG:<code>`` where possible; ``None`` if blank."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"EPSG:{value}"
    text = str(value).strip()
    if not text:
        return None
    upper = text.upper()
    for pattern in _EPSG_PATTERNS:
        m = pattern.match(upper)
        if m:
            return f"EPSG:{int(m.group(1))}"
    if any(p.match(upper) for p in _CRS84_PATTERNS):
        return "OGC:CRS84h" if upper.endswith("H") else "OGC:CRS84"
    return text


def classify_crs(crs: str, extra_projected_metric: Iterable[str] = ()) -> Issue | None:
    """``None`` if ``crs`` (normalised) is a known projected metric CRS, else the issue."""
    if crs in {normalize_crs(c) for c in extra_projected_metric}:
        return None
    m = re.match(r"^EPSG:(\d+)$", crs)
    if m is None:
        if crs.upper() in {"OGC:CRS84", "OGC:CRS84H", "CRS84", "WGS84", "WGS 84"}:
            return Issue(Reason.CRS_NOT_PROJECTED_METRIC, f"{crs} is geographic (degrees)")
        return Issue(Reason.CRS_UNKNOWN, f"{crs} is not a recognised EPSG CRS")
    code = int(m.group(1))
    if _known_projected_metric(code):
        return None
    if code in _GEOGRAPHIC_EPSG:
        return Issue(Reason.CRS_NOT_PROJECTED_METRIC, f"{crs} is geographic/geocentric")
    if code in _UNFIT_PROJECTED_EPSG:
        return Issue(
            Reason.CRS_NOT_PROJECTED_METRIC,
            f"{crs} is a Mercator projection whose scale error is unfit for levelling",
        )
    return Issue(
        Reason.CRS_UNKNOWN,
        f"{crs} is not in the known projected-metric list; add it explicitly via "
        "SurveyValidationConfig.extra_projected_metric_crs if it is one",
    )


# ─── Parsed (raw) file ───────────────────────────────────────────────────────

# canonical field → accepted source names (lower-case, unit annotation stripped)
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "point_id": ("point_id", "id"),
    "x": ("x", "easting"),
    "y": ("y", "northing"),
    "z": ("z", "elevation"),
    "crs": ("crs",),
    "fix_type": ("fix_type",),
    "horizontal_accuracy_m": ("horizontal_accuracy_m", "horizontal_accuracy"),
    "vertical_accuracy_m": ("vertical_accuracy_m", "vertical_accuracy"),
    "observed_at": ("observed_at",),
    "antenna_height_m": ("antenna_height_m", "antenna_height"),
    "base_station_id": ("base_station_id",),
    "vertical_datum": ("vertical_datum", "geoid_model"),
}
_LENGTH_FIELDS = (
    "x",
    "y",
    "z",
    "horizontal_accuracy_m",
    "vertical_accuracy_m",
    "antenna_height_m",
)
_HORIZONTAL_FIELDS = frozenset({"x", "y"})
# Columns a CSV header must carry (crs / vertical_datum / base_station_id may instead
# be declared once at file level).
_CSV_REQUIRED_COLUMNS = (
    "point_id",
    "x",
    "y",
    "z",
    "fix_type",
    "horizontal_accuracy_m",
    "vertical_accuracy_m",
    "observed_at",
)
_FILE_LEVEL_FIELDS = ("crs", "vertical_datum", "base_station_id")

_ALIAS_TO_FIELD = {alias: f for f, aliases in _FIELD_ALIASES.items() for alias in aliases}
_UNIT_ANNOTATION = re.compile(r"^(?P<name>.*?)\s*[\[(]\s*(?P<unit>[^\])]+?)\s*[\])]\s*$")


# ``source_row`` (RawRow / SurveyPoint / RejectedPoint) — where the operator finds the
# point in the saved file:
#   CSV     → 1-based PHYSICAL line number of the record's first line, counting the
#             metadata lines and the header (what a text editor shows);
#   GeoJSON → 0-based index into ``features``.


@dataclass(frozen=True)
class RawRow:
    """One raw record; ``source_row`` as documented above (CSV line / feature index)."""

    source_row: int
    values: tuple[tuple[str, object], ...]
    pre_issues: tuple[Issue, ...] = ()

    def get(self, key: str) -> object:
        for k, v in self.values:
            if k == key:
                return v
        return None


@dataclass(frozen=True)
class ParsedSurveyFile:
    """Output of a parser: raw rows + file-level declarations + file-level issues."""

    source_format: str
    rows: tuple[RawRow, ...]
    declared_crs: str | None = None
    declared_vertical_datum: str | None = None
    declared_base_station_id: str | None = None
    length_factors: tuple[tuple[str, float], ...] = ()
    file_issues: tuple[Issue, ...] = ()

    def factor(self, fname: str) -> float:
        return dict(self.length_factors).get(fname, 1.0)


def _norm_unit(token: str) -> str:
    return token.strip().lower().replace(" ", "_").replace("-", "_")


# Unit declarations (CSV ``# key: value`` metadata, GeoJSON foreign members and feature
# properties). ANY key whose name carries a unit token is a declaration — fail closed:
# a key that is not understood and does not say metres is refused, never ignored.
_GENERAL_UNIT_SCOPE = frozenset(
    {"", "linear", "length", "distance", "coordinate", "coordinates", "default", "all"}
)
_UNIT_SCOPE_FIELDS: dict[str, tuple[str, ...]] = {
    "z": ("z",),
    "elevation": ("z",),
    "elev": ("z",),
    "height": ("z",),
    "vertical": ("z", "vertical_accuracy_m", "antenna_height_m"),
    "x": ("x",),
    "y": ("y",),
    "xy": ("x", "y"),
    "easting": ("x",),
    "northing": ("y",),
    "horizontal": ("x", "y", "horizontal_accuracy_m"),
    "planimetric": ("x", "y"),
    "antenna": ("antenna_height_m",),
    "accuracy": ("horizontal_accuracy_m", "vertical_accuracy_m"),
}
_UNIT_KEY_TOKEN = re.compile(r"^(?P<scope>[a-z0-9]*?)(?:units?|uom)$")
# Column / property names such as ``z_ft`` or ``elevation_m`` carry their unit as a suffix.
_UNIT_SUFFIX = re.compile(
    r"^(?P<base>.+?)_(?P<unit>m|metres?|meters?|ft|feet|foot|usft|us_ft|ift|in|inch|inches"
    r"|cm|mm|km|yd|yds|yard|yards)$"
)


def _unit_key_scope(key: str) -> str | None:
    """Scope of a unit-declaring key (``""`` = all lengths), or ``None`` if not one.

    ``units`` → ``""``; ``z_units`` / ``zunits`` / ``Z Unit`` → ``"z"``;
    ``linear_units`` → ``"linear"``. A key such as ``community`` is not one.
    """
    tokens = [t for t in re.split(r"[^a-z0-9]+", key.strip().lower()) if t]
    for pos, token in enumerate(tokens):
        m = _UNIT_KEY_TOKEN.match(token)
        if m is None:
            continue
        scope_tokens = [*tokens[:pos], m.group("scope"), *tokens[pos + 1 :]]
        return "_".join(t for t in scope_tokens if t)
    return None


def _canon_unit(unit: str) -> str:
    u = _norm_unit(unit)
    return "m" if u in _METRE_TOKENS else u


def _unit_declarations(
    items: Iterable[tuple[str, object]], where: str
) -> tuple[dict[str, str], list[Issue]]:
    """Per-field declared unit from unit-bearing keys; field-specific beats general.

    Two declarations of the same specificity that disagree are a ``UNIT_CONFLICT``;
    a unit key that cannot be mapped to length fields is ``UNSUPPORTED_UNITS``
    unless it declares metres.
    """
    ranked: dict[str, tuple[int, str, str]] = {}  # field → (rank, unit, source key)
    issues: list[Issue] = []
    for key, raw in items:
        scope = _unit_key_scope(str(key))
        if scope is None:
            continue
        if not isinstance(raw, str) or not raw.strip():
            issues.append(
                Issue(FileError.UNSUPPORTED_UNITS, f"{where} {key!r} must be a unit name")
            )
            continue
        unit = _canon_unit(raw)
        if scope in _GENERAL_UNIT_SCOPE:
            fields, rank = _LENGTH_FIELDS, 0
        else:
            parts = scope.split("_")
            mapped = [_UNIT_SCOPE_FIELDS.get(p) for p in parts]
            if any(m is None for m in mapped):
                if unit != "m":
                    issues.append(
                        Issue(
                            FileError.UNSUPPORTED_UNITS,
                            f"{where} {key!r}={raw!r} is a unit declaration this intake "
                            "cannot map to a length field; remove it or declare metres",
                        )
                    )
                continue
            # the intersection of all scope words, e.g. vertical_accuracy → vertical acc.
            fields = tuple(f for f in mapped[0] if all(f in m for m in mapped[1:]))  # type: ignore[union-attr]
            if not fields:
                fields = tuple(dict.fromkeys(f for m in mapped for f in m))  # type: ignore[union-attr]
            rank = 1
        for fname in fields:
            prev = ranked.get(fname)
            if prev is None or rank > prev[0]:
                ranked[fname] = (rank, unit, str(key))
            elif rank == prev[0] and unit != prev[1]:
                issues.append(
                    Issue(
                        FileError.UNIT_CONFLICT,
                        f"{where} {prev[2]!r}={prev[1]} and {key!r}={unit} disagree for {fname}",
                    )
                )
    return {f: u for f, (_r, u, _k) in ranked.items()}, issues


def _resolve_units(
    field_units: Mapping[str, str | None],
    declared_units: Mapping[str, str],
    unit_conversions: Mapping[str, float] | None,
) -> tuple[dict[str, float], list[Issue]]:
    """Return per-field metre factors, or issues if a declared unit is refused.

    ``field_units`` maps canonical length field → its column-level unit annotation
    (``None`` when not annotated); ``declared_units`` maps field → the unit declared
    for it at file level (``_unit_declarations``). A column annotation is the most
    specific statement and wins. ``*_m`` fields are metres by name.
    """
    conv = {_norm_unit(k): float(v) for k, v in (unit_conversions or {}).items()}
    factors: dict[str, float] = {}
    issues: list[Issue] = []
    for fname, annotated in field_units.items():
        named_metres = fname.endswith("_m")
        unit = _norm_unit(annotated) if annotated else None
        if unit and named_metres and unit not in _METRE_TOKENS:
            issues.append(
                Issue(FileError.UNIT_CONFLICT, f"{fname} is metres by name but annotated {unit}")
            )
            continue
        if unit is None:
            file_u = declared_units.get(fname)
            if file_u is not None and file_u not in _METRE_TOKENS and named_metres:
                issues.append(
                    Issue(
                        FileError.UNIT_CONFLICT,
                        f"file declares units {file_u} but {fname} is metres by name",
                    )
                )
                continue
            unit = "m" if named_metres else (file_u or "m")
        if unit in _METRE_TOKENS:
            factors[fname] = 1.0
            continue
        if fname in _HORIZONTAL_FIELDS:
            issues.append(
                Issue(
                    FileError.UNSUPPORTED_UNITS,
                    f"{fname} declared in {unit}: horizontal coordinates must be in the "
                    "projected CRS's metres (reproject instead of converting)",
                )
            )
            continue
        factor = conv.get(unit)
        if factor is None:
            issues.append(
                Issue(
                    FileError.UNSUPPORTED_UNITS,
                    f"{fname} declared in {unit} and no explicit conversion was given",
                )
            )
            continue
        if not math.isfinite(factor) or factor <= 0:
            issues.append(Issue(FileError.UNSUPPORTED_UNITS, f"invalid conversion for {unit}"))
            continue
        factors[fname] = factor
    return factors, issues


def _field_and_unit(name: str) -> tuple[str | None, str | None]:
    """Canonical field + unit for a column/property name (``z [ft]``, ``z_ft``, ``z``)."""
    name = name.strip()
    unit = None
    # A column's name is short; twice the brackets take this pattern four times as long.
    m = _UNIT_ANNOTATION.match(name) if len(name) <= 200 else None
    if m:
        name, unit = m.group("name").strip(), m.group("unit")
    lowered = name.lower()
    canonical = _ALIAS_TO_FIELD.get(lowered)
    if canonical is None and unit is None:
        sm = _UNIT_SUFFIX.match(lowered)
        if sm and sm.group("base") in _ALIAS_TO_FIELD:
            canonical = _ALIAS_TO_FIELD[sm.group("base")]
            unit = sm.group("unit")
    return canonical, unit


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def parse_csv(
    text: str,
    *,
    unit_conversions: Mapping[str, float] | None = None,
    delimiter: str | None = None,
) -> ParsedSurveyFile:
    """Parse a saved CSV point file.

    Leading ``# key: value`` lines are file-level declarations: ``crs``,
    ``vertical_datum`` (or ``geoid_model``), ``base_station_id`` and unit
    declarations. Any key naming a unit (``units``, ``unit``, ``linear_units``,
    ``z_units``, ``vertical_unit`` …) is a declaration; one that cannot be mapped to
    length fields is refused unless it says metres. Column headers may carry a unit
    annotation (``z [ft]``, ``z (m)``) or suffix (``z_ft``, ``elevation_m``).
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    meta: dict[str, str] = {}
    body_start = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            body_start = idx + 1
            continue
        if stripped.startswith("#"):
            body_start = idx + 1
            key, sep, value = stripped.lstrip("#").partition(":")
            if sep:
                meta[key.strip().lower()] = value.strip()
            continue
        break
    body = lines[body_start:]
    if not any(line.strip() for line in body):
        return ParsedSurveyFile("csv", (), file_issues=(Issue(FileError.EMPTY_FILE, "no rows"),))

    if delimiter is None:
        header_line = body[0]
        delimiter = max((",", ";", "\t"), key=header_line.count)
    reader = csv.reader(io.StringIO("\n".join(body)), delimiter=delimiter)
    try:
        header = next(reader)
    except (StopIteration, csv.Error) as exc:  # pragma: no cover - defensive
        return ParsedSurveyFile("csv", (), file_issues=(Issue(FileError.MALFORMED_FILE, str(exc)),))

    columns: list[str | None] = []
    field_units: dict[str, str | None] = {}
    issues: list[Issue] = []
    unit_columns: dict[int, str] = {}  # per-row unit columns — refused unless metres
    for pos, raw_name in enumerate(header):
        canonical, unit = _field_and_unit(raw_name)
        if canonical is None and _unit_key_scope(raw_name) is not None:
            unit_columns[pos] = raw_name.strip()
        if canonical is not None and canonical in columns:
            issues.append(Issue(FileError.MALFORMED_FILE, f"column {canonical} appears twice"))
        columns.append(canonical)
        if canonical in _LENGTH_FIELDS:
            field_units[canonical] = unit

    missing = [c for c in _CSV_REQUIRED_COLUMNS if c not in columns]
    if missing:
        issues.append(
            Issue(FileError.MISSING_REQUIRED_COLUMNS, "missing columns: " + ", ".join(missing))
        )

    declared = {
        "crs": normalize_crs(meta.get("crs")),
        "vertical_datum": (meta.get("vertical_datum") or meta.get("geoid_model") or None),
        "base_station_id": meta.get("base_station_id") or None,
    }
    declared_units, decl_issues = _unit_declarations(meta.items(), "metadata")
    issues.extend(decl_issues)
    factors, unit_issues = _resolve_units(field_units, declared_units, unit_conversions)
    issues.extend(unit_issues)

    rows: list[RawRow] = []
    try:
        # 1-based physical line = lines before the CSV body + the record's first line
        # within the body (reader.line_num is where the previous record ENDED, so a
        # quoted multi-line cell does not shift later rows).
        prev_end = reader.line_num
        for record in reader:
            first_line = body_start + prev_end + 1
            prev_end = reader.line_num
            if not any(cell.strip() for cell in record):
                continue
            for pos in list(unit_columns):
                cell = record[pos].strip() if pos < len(record) else ""
                if cell and _canon_unit(cell) != "m":
                    issues.append(
                        Issue(
                            FileError.UNSUPPORTED_UNITS,
                            f"column {unit_columns.pop(pos)!r} declares {cell!r} per row; "
                            "declare units once (metadata or header annotation) instead",
                        )
                    )
            values = [
                (col, _blank_to_none(cell.strip()))
                for col, cell in zip(columns, record, strict=False)
                if col is not None
            ]
            pre: tuple[Issue, ...] = ()
            if len(record) != len(header):
                pre = (
                    Issue(
                        Reason.INVALID_VALUE,
                        f"row has {len(record)} cells, header has {len(header)}",
                    ),
                )
            rows.append(RawRow(first_line, tuple(values), pre))
    except csv.Error as exc:
        issues.append(Issue(FileError.MALFORMED_FILE, str(exc)))

    if not rows and not issues:
        issues.append(Issue(FileError.NO_POINTS, "header without data rows"))
    return ParsedSurveyFile(
        "csv",
        tuple(rows),
        declared_crs=declared["crs"],
        declared_vertical_datum=declared["vertical_datum"],
        declared_base_station_id=declared["base_station_id"],
        length_factors=tuple(sorted(factors.items())),
        file_issues=tuple(issues),
    )


def _geojson_crs_member(crs: object) -> str | None:
    if not isinstance(crs, Mapping):
        return normalize_crs(crs) if crs is not None else None
    props = crs.get("properties") or {}
    if crs.get("type") == "name":
        return normalize_crs(props.get("name"))
    if crs.get("type") == "EPSG":
        return normalize_crs(props.get("code"))
    return f"unsupported-crs-member:{crs.get('type')}"


def parse_geojson(
    data: str | Mapping,
    *,
    unit_conversions: Mapping[str, float] | None = None,
) -> ParsedSurveyFile:
    """Parse a saved GeoJSON FeatureCollection of Point features.

    Collection-level declarations: the (legacy) ``crs`` member and the foreign
    members ``vertical_datum``, ``base_station_id`` and unit declarations (any member
    naming a unit: ``units``, ``unit``, ``z_units`` …; same rules as ``parse_csv``).
    Feature properties that state a non-metre unit (``units: ft``, ``elevation_ft``)
    are refused. Without any CRS declaration RFC 7946 implies WGS 84 geographic —
    which this intake rejects.
    """
    if isinstance(data, str):
        if not data.strip():
            return ParsedSurveyFile(
                "geojson", (), file_issues=(Issue(FileError.EMPTY_FILE, "empty"),)
            )
        try:
            data = json.loads(data)
        except json.JSONDecodeError as exc:
            return ParsedSurveyFile(
                "geojson", (), file_issues=(Issue(FileError.MALFORMED_FILE, str(exc)),)
            )
    if not isinstance(data, Mapping) or data.get("type") != "FeatureCollection":
        return ParsedSurveyFile(
            "geojson",
            (),
            file_issues=(Issue(FileError.MALFORMED_FILE, "expected a FeatureCollection"),),
        )
    features = data.get("features")
    if not isinstance(features, list):
        return ParsedSurveyFile(
            "geojson", (), file_issues=(Issue(FileError.MALFORMED_FILE, "features not a list"),)
        )
    if not features:
        return ParsedSurveyFile(
            "geojson", (), file_issues=(Issue(FileError.NO_POINTS, "no features"),)
        )

    declared_crs = _geojson_crs_member(data.get("crs"))
    implied_crs = declared_crs or "EPSG:4326"  # RFC 7946 §4
    issues: list[Issue] = []
    field_units: dict[str, str | None] = {f: None for f in _LENGTH_FIELDS}
    members = [(k, v) for k, v in data.items() if k not in ("type", "features", "crs", "bbox")]
    declared_units, decl_issues = _unit_declarations(members, "member")
    issues.extend(decl_issues)
    factors, unit_issues = _resolve_units(field_units, declared_units, unit_conversions)
    issues.extend(unit_issues)
    # Feature-level unit statements (a ``units`` property, ``elevation_ft``…) would
    # make the coordinate units ambiguous: refused unless they say metres.
    feature_unit_refusals: dict[str, Issue] = {}

    rows: list[RawRow] = []
    for idx, feat in enumerate(features):
        pre: list[Issue] = []
        values: dict[str, object] = {}
        if not isinstance(feat, Mapping) or feat.get("type") != "Feature":
            rows.append(RawRow(idx, (), (Issue(Reason.INVALID_VALUE, "not a Feature"),)))
            continue
        props = feat.get("properties") or {}
        if not isinstance(props, Mapping):
            props = {}
        for key, value in props.items():
            canonical, unit = _field_and_unit(str(key))
            if unit is not None and _canon_unit(unit) != "m":
                feature_unit_refusals.setdefault(
                    str(key),
                    Issue(
                        FileError.UNSUPPORTED_UNITS,
                        f"feature property {key!r} is in {unit}; declare file units with a "
                        "collection-level member (e.g. z_units) instead",
                    ),
                )
                continue
            if _unit_key_scope(str(key)) is not None:
                if not (isinstance(value, str) and _canon_unit(value) == "m"):
                    feature_unit_refusals.setdefault(
                        str(key),
                        Issue(
                            FileError.UNSUPPORTED_UNITS,
                            f"feature property {key!r}={value!r} declares units per feature; "
                            "declare them once at collection level instead",
                        ),
                    )
                continue
            if canonical is not None and canonical not in ("x", "y"):
                values[canonical] = _blank_to_none(value)
        if values.get("point_id") is None and feat.get("id") is not None:
            values["point_id"] = feat.get("id")
        elif (
            feat.get("id") is not None
            and values.get("point_id") is not None
            and str(feat.get("id")) != str(values["point_id"])
        ):
            pre.append(Issue(Reason.INVALID_VALUE, "feature id and properties.point_id differ"))
        geom = feat.get("geometry")
        if not isinstance(geom, Mapping) or geom.get("type") != "Point":
            gtype = geom.get("type") if isinstance(geom, Mapping) else None
            pre.append(Issue(Reason.GEOMETRY_NOT_POINT, f"geometry type {gtype!r}"))
        else:
            coords = geom.get("coordinates")
            if not isinstance(coords, Sequence) or isinstance(coords, str) or len(coords) < 2:
                pre.append(Issue(Reason.INVALID_VALUE, "point coordinates malformed"))
            else:
                values["x"], values["y"] = coords[0], coords[1]
                if len(coords) >= 3:
                    if values.get("z") is not None and _num_equal(values["z"], coords[2]) is False:
                        pre.append(
                            Issue(Reason.INVALID_VALUE, "coordinate z and properties.z differ")
                        )
                    values["z"] = coords[2]
        if values.get("crs") is None:
            values["crs"] = implied_crs
        else:
            values["crs"] = normalize_crs(values["crs"])
        rows.append(RawRow(idx, tuple(sorted(values.items())), tuple(pre)))

    issues.extend(feature_unit_refusals[k] for k in sorted(feature_unit_refusals))
    vd = data.get("vertical_datum") or data.get("geoid_model")
    bs = data.get("base_station_id")
    return ParsedSurveyFile(
        "geojson",
        tuple(rows),
        declared_crs=declared_crs,
        declared_vertical_datum=str(vd).strip() if vd else None,
        declared_base_station_id=str(bs).strip() if bs else None,
        length_factors=tuple(sorted(factors.items())),
        file_issues=tuple(issues),
    )


def _num_equal(a: object, b: object) -> bool | None:
    try:
        return math.isclose(float(a), float(b), abs_tol=1e-9)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# ─── Validation ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SurveyValidationConfig:
    """Configurable validation inputs. Every numeric value here is a DEFAULT."""

    allowed_fix_types: frozenset[str] = DEFAULT_ALLOWED_FIX_TYPES
    max_horizontal_accuracy_m: float = DEFAULT_MAX_HORIZONTAL_ACCURACY_M
    max_vertical_accuracy_m: float = DEFAULT_MAX_VERTICAL_ACCURACY_M
    coincident_tolerance_m: float = DEFAULT_COINCIDENT_TOLERANCE_M
    min_points: int = DEFAULT_MIN_POINTS
    require_base_station: bool = True
    allow_multiple_base_stations: bool = False
    expected_crs: str | None = None
    expected_vertical_datum: str | None = None
    expected_base_station_id: str | None = None
    extra_projected_metric_crs: frozenset[str] = frozenset()
    z_is_antenna_phase_center: bool = False
    outlier_neighbours: int = DEFAULT_OUTLIER_NEIGHBOURS
    outlier_min_neighbours: int = DEFAULT_OUTLIER_MIN_NEIGHBOURS
    outlier_threshold: float = DEFAULT_OUTLIER_THRESHOLD
    outlier_mad_floor_m: float = DEFAULT_OUTLIER_MAD_FLOOR_M

    def __post_init__(self) -> None:
        unknown = set(self.allowed_fix_types) - set(FIX_TYPES)
        if unknown:
            raise ValueError(f"unknown fix types in allow-list: {sorted(unknown)}")
        if not self.allowed_fix_types:
            raise ValueError("allowed_fix_types must not be empty")
        for name in (
            "max_horizontal_accuracy_m",
            "max_vertical_accuracy_m",
            "outlier_threshold",
            "outlier_mad_floor_m",
        ):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if not math.isfinite(self.coincident_tolerance_m) or self.coincident_tolerance_m < 0:
            raise ValueError("coincident_tolerance_m must be >= 0")
        if self.min_points < 1 or self.outlier_min_neighbours < 3:
            raise ValueError("min_points >= 1 and outlier_min_neighbours >= 3 required")
        if self.outlier_neighbours < self.outlier_min_neighbours:
            raise ValueError("outlier_neighbours must be >= outlier_min_neighbours")


@dataclass(frozen=True)
class SurveyPoint:
    """An accepted point. ``source_row``: CSV 1-based physical line, GeoJSON 0-based
    feature index (see the note above ``RawRow``); it is not part of the digest."""

    point_id: str
    x: float
    y: float
    z: float
    crs: str
    fix_type: str
    horizontal_accuracy_m: float
    vertical_accuracy_m: float
    observed_at: str  # timezone-aware ISO 8601, normalised to UTC
    vertical_datum: str
    antenna_height_m: float | None = None
    base_station_id: str | None = None
    source_row: int = field(default=-1, compare=False)

    def canonical(self) -> dict:
        """Digest payload — excludes ``source_row`` (file position is not data)."""
        return {
            "point_id": self.point_id,
            "x": self.x,
            "y": self.y,
            "z": self.z,
            "crs": self.crs,
            "fix_type": self.fix_type,
            "horizontal_accuracy_m": self.horizontal_accuracy_m,
            "vertical_accuracy_m": self.vertical_accuracy_m,
            "observed_at": self.observed_at,
            "vertical_datum": self.vertical_datum,
            "antenna_height_m": self.antenna_height_m,
            "base_station_id": self.base_station_id,
        }

    def to_dict(self) -> dict:
        return {**self.canonical(), "source_row": self.source_row}


@dataclass(frozen=True)
class RejectedPoint:
    """A rejected record. ``source_row``: CSV 1-based physical line, GeoJSON 0-based
    feature index (see the note above ``RawRow``)."""

    source_row: int
    point_id: str | None
    reasons: tuple[Issue, ...]

    @property
    def codes(self) -> frozenset[Reason]:
        return frozenset(i.code for i in self.reasons)  # type: ignore[misc]

    def to_dict(self) -> dict:
        return {
            "source_row": self.source_row,
            "point_id": self.point_id,
            "reasons": [r.to_dict() for r in self.reasons],
        }


@dataclass(frozen=True)
class OutlierFlag:
    """A robust local outlier flag. The point stays in ``accepted``."""

    point_id: str
    z: float
    expected_z: float
    residual_m: float
    robust_score: float
    neighbours: int
    method: str  # "local_plane" | "local_median"

    def to_dict(self) -> dict:
        return {
            "point_id": self.point_id,
            "z": self.z,
            "expected_z": self.expected_z,
            "residual_m": self.residual_m,
            "robust_score": self.robust_score,
            "neighbours": self.neighbours,
            "method": self.method,
        }


@dataclass(frozen=True)
class SurveySummary:
    total_rows: int
    accepted_count: int
    rejected_count: int
    flagged_outlier_count: int
    outlier_check: str  # "done" | "skipped: <why>"
    reason_counts: tuple[tuple[str, int], ...]
    fix_type_counts: tuple[tuple[str, int], ...]
    bbox: tuple[float, float, float, float] | None  # min_x, min_y, max_x, max_y
    z_min: float | None
    z_max: float | None
    z_mean: float | None
    z_median: float | None
    max_horizontal_accuracy_m: float | None
    max_vertical_accuracy_m: float | None
    observed_from: str | None
    observed_to: str | None

    def to_dict(self) -> dict:
        return {
            "total_rows": self.total_rows,
            "accepted_count": self.accepted_count,
            "rejected_count": self.rejected_count,
            "flagged_outlier_count": self.flagged_outlier_count,
            "outlier_check": self.outlier_check,
            "reason_counts": dict(self.reason_counts),
            "fix_type_counts": dict(self.fix_type_counts),
            "bbox": list(self.bbox) if self.bbox else None,
            "z_min": self.z_min,
            "z_max": self.z_max,
            "z_mean": self.z_mean,
            "z_median": self.z_median,
            "max_horizontal_accuracy_m": self.max_horizontal_accuracy_m,
            "max_vertical_accuracy_m": self.max_vertical_accuracy_m,
            "observed_from": self.observed_from,
            "observed_to": self.observed_to,
        }


@dataclass(frozen=True)
class SurveyIntakeResult:
    accepted: tuple[SurveyPoint, ...]  # sorted by point_id
    rejected: tuple[RejectedPoint, ...]  # sorted by source_row
    outliers: tuple[OutlierFlag, ...]  # sorted by point_id; flagged, NOT dropped
    file_issues: tuple[Issue, ...]
    summary: SurveySummary
    crs: str | None
    vertical_datum: str | None
    base_station_ids: tuple[str, ...]
    digest: str  # sha256 of the accepted set, order-independent
    source_format: str
    config: SurveyValidationConfig

    @property
    def ok(self) -> bool:
        return not self.file_issues

    def to_dict(self) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "ok": self.ok,
            "source_format": self.source_format,
            "crs": self.crs,
            "vertical_datum": self.vertical_datum,
            "base_station_ids": list(self.base_station_ids),
            "digest": self.digest,
            "accepted": [p.to_dict() for p in self.accepted],
            "rejected": [r.to_dict() for r in self.rejected],
            "outliers": [o.to_dict() for o in self.outliers],
            "file_issues": [i.to_dict() for i in self.file_issues],
            "summary": self.summary.to_dict(),
        }


def digest_points(points: Iterable[SurveyPoint]) -> str:
    """sha256 of the canonical, point_id-sorted accepted set (order-independent)."""
    payload = {
        "schema": SCHEMA_VERSION,
        "points": sorted((p.canonical() for p in points), key=lambda d: d["point_id"]),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _to_float(value: object, fname: str, issues: list[Issue], *, factor: float = 1.0):
    if value is None:
        return None
    if isinstance(value, bool):
        issues.append(Issue(Reason.INVALID_NUMBER, f"{fname} is a boolean"))
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        issues.append(Issue(Reason.INVALID_NUMBER, f"{fname}={value!r} is not a number"))
        return None
    if not math.isfinite(number):
        issues.append(Issue(Reason.INVALID_NUMBER, f"{fname} is not finite"))
        return None
    return number * factor


def _str_or_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _norm_fix_type(value: str) -> str:
    return re.sub(r"[\s\-]+", "_", value.strip().lower())


def _parse_timestamp(value: object, issues: list[Issue]) -> str | None:
    text = _str_or_none(value)
    if text is None:
        issues.append(Issue(Reason.MISSING_FIELD, "observed_at"))
        return None
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        issues.append(Issue(Reason.INVALID_TIMESTAMP, f"observed_at={text!r} is not ISO 8601"))
        return None
    if ts.tzinfo is None or ts.utcoffset() is None:
        issues.append(Issue(Reason.NAIVE_TIMESTAMP, f"observed_at={text!r} has no UTC offset"))
        return None
    return ts.astimezone(UTC).isoformat()


@dataclass
class _Candidate:
    row: RawRow
    issues: list[Issue]
    point_id: str | None = None
    point: dict | None = None


def _check_row(
    row: RawRow, parsed: ParsedSurveyFile, cfg: SurveyValidationConfig, ref_crs: str | None
) -> _Candidate:
    issues: list[Issue] = list(row.pre_issues)
    cand = _Candidate(row, issues)
    point_id = _str_or_none(row.get("point_id"))
    cand.point_id = point_id
    if point_id is None:
        issues.append(Issue(Reason.MISSING_FIELD, "point_id"))

    nums: dict[str, float | None] = {}
    for fname in ("x", "y", "z", "horizontal_accuracy_m", "vertical_accuracy_m"):
        raw = row.get(fname)
        if raw is None:
            issues.append(Issue(Reason.MISSING_FIELD, fname))
            nums[fname] = None
        else:
            nums[fname] = _to_float(raw, fname, issues, factor=parsed.factor(fname))
    antenna = _to_float(
        row.get("antenna_height_m"),
        "antenna_height_m",
        issues,
        factor=parsed.factor("antenna_height_m"),
    )
    for fname in ("horizontal_accuracy_m", "vertical_accuracy_m"):
        if nums[fname] is not None and nums[fname] < 0:  # type: ignore[operator]
            issues.append(Issue(Reason.INVALID_VALUE, f"{fname} is negative"))
            nums[fname] = None
    if antenna is not None and antenna < 0:
        issues.append(Issue(Reason.INVALID_VALUE, "antenna_height_m is negative"))
        antenna = None

    fix_raw = _str_or_none(row.get("fix_type"))
    fix_type = None
    if fix_raw is None:
        issues.append(Issue(Reason.MISSING_FIELD, "fix_type"))
    else:
        fix_type = _norm_fix_type(fix_raw)
        if fix_type not in FIX_TYPES:
            issues.append(Issue(Reason.UNKNOWN_FIX_TYPE, f"fix_type={fix_raw!r}"))
            fix_type = None
        elif fix_type not in cfg.allowed_fix_types:
            issues.append(
                Issue(
                    Reason.FIX_TYPE_NOT_ALLOWED,
                    f"{fix_type} not in allow-list {sorted(cfg.allowed_fix_types)}",
                )
            )

    h_acc, v_acc = nums["horizontal_accuracy_m"], nums["vertical_accuracy_m"]
    if h_acc is not None and h_acc > cfg.max_horizontal_accuracy_m:
        issues.append(
            Issue(
                Reason.HORIZONTAL_ACCURACY_EXCEEDED,
                f"{h_acc} m > {cfg.max_horizontal_accuracy_m} m",
            )
        )
    if v_acc is not None and v_acc > cfg.max_vertical_accuracy_m:
        issues.append(
            Issue(
                Reason.VERTICAL_ACCURACY_EXCEEDED,
                f"{v_acc} m > {cfg.max_vertical_accuracy_m} m",
            )
        )

    observed_at = _parse_timestamp(row.get("observed_at"), issues)

    crs = normalize_crs(row.get("crs")) or parsed.declared_crs
    if crs is None:
        issues.append(Issue(Reason.CRS_MISSING, "no crs column value or file declaration"))
    else:
        crs_issue = classify_crs(crs, cfg.extra_projected_metric_crs)
        if crs_issue is not None:
            issues.append(crs_issue)
        elif ref_crs is not None and crs != ref_crs:
            issues.append(Issue(Reason.CRS_MISMATCH, f"{crs} != expected {ref_crs}"))

    datum = _str_or_none(row.get("vertical_datum")) or parsed.declared_vertical_datum
    ref_datum = cfg.expected_vertical_datum or parsed.declared_vertical_datum
    if datum is None:
        issues.append(Issue(Reason.VERTICAL_DATUM_MISSING, "no vertical datum / geoid model"))
    elif ref_datum is not None and datum.casefold() != ref_datum.casefold():
        issues.append(Issue(Reason.VERTICAL_DATUM_MISMATCH, f"{datum} != expected {ref_datum}"))

    base = _str_or_none(row.get("base_station_id")) or parsed.declared_base_station_id
    ref_base = cfg.expected_base_station_id or parsed.declared_base_station_id
    if base is None:
        if cfg.require_base_station and fix_type in BASE_REFERENCED_FIX_TYPES:
            issues.append(Issue(Reason.BASE_STATION_MISSING, f"{fix_type} needs a base station"))
    elif ref_base is not None and base != ref_base and not cfg.allow_multiple_base_stations:
        issues.append(Issue(Reason.BASE_STATION_MISMATCH, f"{base} != expected {ref_base}"))

    z = nums["z"]
    if cfg.z_is_antenna_phase_center and z is not None:
        if antenna is None:
            issues.append(
                Issue(Reason.ANTENNA_HEIGHT_MISSING, "z is antenna phase centre; height needed")
            )
        else:
            z = z - antenna

    if not issues:
        cand.point = {
            "point_id": point_id,
            "x": nums["x"],
            "y": nums["y"],
            "z": z,
            "crs": crs,
            "fix_type": fix_type,
            "horizontal_accuracy_m": h_acc,
            "vertical_accuracy_m": v_acc,
            "observed_at": observed_at,
            "vertical_datum": datum,
            "antenna_height_m": antenna,
            "base_station_id": base,
            "source_row": row.source_row,
        }
    return cand


def _enforce_single(
    live: list[_Candidate],
    key: str,
    reason: Reason,
    file_error: FileError,
    file_issues: list[Issue],
    *,
    fold: bool = False,
) -> None:
    """With no reference value, all surviving rows must agree on ``key``."""
    values = {(c.point[key].casefold() if fold else c.point[key]) for c in live}  # type: ignore[index]
    values.discard(None)
    if len(values) <= 1:
        return
    listed = ", ".join(sorted(values))
    file_issues.append(Issue(file_error, f"{key} differs across points: {listed}"))
    for c in live:
        c.issues.append(Issue(reason, f"{key} differs across points: {listed}"))


class _GridIndex:
    """Uniform-bucket spatial index over (x, y) with deterministic iteration."""

    def __init__(self, pts: Sequence[tuple[float, float]], cell: float) -> None:
        self.cell = cell if cell > 0 else 1.0
        self.buckets: dict[tuple[int, int], list[int]] = {}
        self.pts = pts
        for i, (x, y) in enumerate(pts):
            self.buckets.setdefault(self._key(x, y), []).append(i)
        keys = list(self.buckets) or [(0, 0)]
        self.kx_range = (min(k[0] for k in keys), max(k[0] for k in keys))
        self.ky_range = (min(k[1] for k in keys), max(k[1] for k in keys))

    def _key(self, x: float, y: float) -> tuple[int, int]:
        return (math.floor(x / self.cell), math.floor(y / self.cell))

    def within(self, x: float, y: float, radius: float) -> list[tuple[float, int]]:
        kx0, ky0 = self._key(x - radius, y - radius)
        kx1, ky1 = self._key(x + radius, y + radius)
        r2 = radius * radius
        out: list[tuple[float, int]] = []
        for kx in range(kx0, kx1 + 1):
            for ky in range(ky0, ky1 + 1):
                for i in self.buckets.get((kx, ky), ()):
                    px, py = self.pts[i]
                    d2 = (px - x) ** 2 + (py - y) ** 2
                    if d2 <= r2:
                        out.append((d2, i))
        out.sort()
        return out

    @staticmethod
    def _ring_keys(cx: int, cy: int, ring: int) -> Iterable[tuple[int, int]]:
        """Bucket keys on the perimeter of the square ring — O(ring), not O(ring²)."""
        if ring == 0:
            yield (cx, cy)
            return
        for kx in range(cx - ring, cx + ring + 1):
            yield (kx, cy - ring)
            yield (kx, cy + ring)
        for ky in range(cy - ring + 1, cy + ring):
            yield (cx - ring, ky)
            yield (cx + ring, ky)

    def knn(self, x: float, y: float, k: int, exclude: int) -> list[int]:
        """k nearest indices (ties broken by index) — expanding bucket rings."""
        cx, cy = self._key(x, y)
        found: list[tuple[float, int]] = []
        ring = 0
        max_ring = 1 + max(
            abs(cx - self.kx_range[0]),
            abs(cx - self.kx_range[1]),
            abs(cy - self.ky_range[0]),
            abs(cy - self.ky_range[1]),
        )
        while ring <= max_ring:
            for key in self._ring_keys(cx, cy, ring):
                for i in self.buckets.get(key, ()):
                    if i != exclude:
                        px, py = self.pts[i]
                        found.append(((px - x) ** 2 + (py - y) ** 2, i))
            found.sort()
            # every point outside the scanned rings is at least ring*cell away
            if len(found) >= k and found[k - 1][0] <= (ring * self.cell) ** 2:
                break
            ring += 1
        return [i for _, i in found[:k]]


def _median(values: Sequence[float]) -> float:
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def _fit_plane(xs: Sequence[float], ys: Sequence[float], zs: Sequence[float]):
    """Least-squares z = a + b·dx + c·dy about the centroid; ``None`` if degenerate."""
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sxy = syy = sxz = syz = 0.0
    mz = sum(zs) / n
    for x, y, z in zip(xs, ys, zs, strict=True):
        dx, dy, dz = x - mx, y - my, z - mz
        sxx += dx * dx
        sxy += dx * dy
        syy += dy * dy
        sxz += dx * dz
        syz += dy * dz
    det = sxx * syy - sxy * sxy
    scale = max(sxx, syy, 1e-12)
    if abs(det) <= 1e-9 * scale * scale:
        return None
    b = (sxz * syy - syz * sxy) / det
    c = (syz * sxx - sxz * sxy) / det
    return lambda x, y: mz + b * (x - mx) + c * (y - my)


def _robust_scale(residuals: Sequence[float], floor: float) -> tuple[float, float]:
    centre = _median(residuals)
    mad = _median([abs(r - centre) for r in residuals])
    return centre, _MAD_TO_SIGMA * max(mad, floor)


def _flag_outliers(
    points: Sequence[SurveyPoint], cfg: SurveyValidationConfig
) -> tuple[tuple[OutlierFlag, ...], str]:
    """Local robust outlier flags (detrended by a trimmed local plane, MAD-scaled)."""
    n = len(points)
    if n < cfg.outlier_min_neighbours + 1:
        return (), f"skipped: {n} points < {cfg.outlier_min_neighbours + 1} needed"
    xy = [(p.x, p.y) for p in points]
    xs = [p.x for p in points]
    ys = [p.y for p in points]
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    # Size buckets from a NON-degenerate span: an axis-aligned transect has zero area,
    # and an area-only cell (≈1 mm) made knn walk ~10⁴ rings per point (review blocker).
    span = max(width, height, cfg.coincident_tolerance_m, 1e-3)
    per_bucket = cfg.outlier_neighbours / n
    cell = max(math.sqrt(width * height * per_bucket), span * per_bucket)
    index = _GridIndex(xy, cell)
    k = min(cfg.outlier_neighbours, n - 1)
    flags: list[OutlierFlag] = []
    for i, p in enumerate(points):
        nb = index.knn(p.x, p.y, k, exclude=i)
        nb_pts = [points[j] for j in nb]
        expected, centre, sigma, method = _local_model(nb_pts, cfg, p.x, p.y)
        residual = p.z - expected
        score = abs(residual - centre) / sigma
        if score > cfg.outlier_threshold:
            flags.append(
                OutlierFlag(
                    point_id=p.point_id,
                    z=p.z,
                    expected_z=expected,
                    residual_m=residual,
                    robust_score=score,
                    neighbours=len(nb_pts),
                    method=method,
                )
            )
    flags.sort(key=lambda f: f.point_id)
    return tuple(flags), "done"


def _local_model(nb: Sequence[SurveyPoint], cfg: SurveyValidationConfig, x: float, y: float):
    """Expected z at (x, y) from neighbours, plus the robust residual centre/scale."""
    pts = list(nb)
    for _ in range(2):  # fit, trim neighbour outliers once, refit
        plane = _fit_plane([q.x for q in pts], [q.y for q in pts], [q.z for q in pts])
        if plane is None:
            zs = [q.z for q in pts]
            centre_z = _median(zs)
            _c, sigma = _robust_scale([z - centre_z for z in zs], cfg.outlier_mad_floor_m)
            return centre_z, 0.0, sigma, "local_median"
        res = [q.z - plane(q.x, q.y) for q in pts]
        centre, sigma = _robust_scale(res, cfg.outlier_mad_floor_m)
        kept = [
            q
            for q, r in zip(pts, res, strict=True)
            if abs(r - centre) / sigma <= cfg.outlier_threshold
        ]
        if len(kept) == len(pts) or len(kept) < 3:
            break
        pts = kept
    return plane(x, y), centre, sigma, "local_plane"


def _coincident_groups(live: list[_Candidate], tol: float) -> None:
    if tol <= 0 or len(live) < 2:
        return
    pts = [(c.point["x"], c.point["y"]) for c in live]  # type: ignore[index]
    index = _GridIndex(pts, tol)
    for i, cand in enumerate(live):
        x, y = pts[i]
        others = [j for _, j in index.within(x, y, tol) if j != i]
        if others:
            names = sorted(str(live[j].point_id) for j in others)
            cand.issues.append(
                Issue(
                    Reason.COINCIDENT_POINT,
                    f"within {tol} m of {', '.join(names)}",
                )
            )


def validate_survey(
    parsed: ParsedSurveyFile, config: SurveyValidationConfig | None = None
) -> SurveyIntakeResult:
    """Validate parsed rows into a frozen ``SurveyIntakeResult`` (pure, deterministic)."""
    cfg = config or SurveyValidationConfig()
    file_issues: list[Issue] = list(parsed.file_issues)
    if file_issues:
        return _build_result(parsed, cfg, [], [], file_issues)

    ref_crs = normalize_crs(cfg.expected_crs) or parsed.declared_crs
    cands = [_check_row(row, parsed, cfg, ref_crs) for row in parsed.rows]

    # Set-level consistency among rows that passed every per-point check.
    live = [c for c in cands if not c.issues]
    if ref_crs is None:
        _enforce_single(live, "crs", Reason.CRS_MISMATCH, FileError.CRS_INCONSISTENT, file_issues)
    if cfg.expected_vertical_datum is None and parsed.declared_vertical_datum is None:
        _enforce_single(
            live,
            "vertical_datum",
            Reason.VERTICAL_DATUM_MISMATCH,
            FileError.VERTICAL_DATUM_INCONSISTENT,
            file_issues,
            fold=True,
        )
    if (
        cfg.expected_base_station_id is None
        and parsed.declared_base_station_id is None
        and not cfg.allow_multiple_base_stations
    ):
        _enforce_single(
            live,
            "base_station_id",
            Reason.BASE_STATION_MISMATCH,
            FileError.BASE_STATION_INCONSISTENT,
            file_issues,
        )

    # Duplicate ids across ALL rows (a rejected twin still makes the id ambiguous).
    id_counts = Counter(c.point_id for c in cands if c.point_id is not None)
    for c in cands:
        if c.point_id is not None and id_counts[c.point_id] > 1:
            c.issues.append(
                Issue(Reason.DUPLICATE_POINT_ID, f"{c.point_id} occurs {id_counts[c.point_id]}x")
            )

    _coincident_groups([c for c in cands if not c.issues], cfg.coincident_tolerance_m)

    accepted = [SurveyPoint(**c.point) for c in cands if not c.issues]  # type: ignore[arg-type]
    rejected = [
        RejectedPoint(c.row.source_row, c.point_id, tuple(c.issues)) for c in cands if c.issues
    ]
    if len(accepted) < cfg.min_points:
        file_issues.append(
            Issue(
                FileError.INSUFFICIENT_POINTS,
                f"{len(accepted)} accepted point(s) < min_points={cfg.min_points}",
            )
        )
    return _build_result(parsed, cfg, accepted, rejected, file_issues)


def _build_result(
    parsed: ParsedSurveyFile,
    cfg: SurveyValidationConfig,
    accepted: list[SurveyPoint],
    rejected: list[RejectedPoint],
    file_issues: list[Issue],
) -> SurveyIntakeResult:
    accepted = sorted(accepted, key=lambda p: p.point_id)
    rejected = sorted(rejected, key=lambda r: r.source_row)
    outliers, outlier_state = (
        _flag_outliers(accepted, cfg) if accepted else ((), "skipped: no accepted points")
    )
    reason_counts = Counter(i.code.value for r in rejected for i in r.reasons)
    zs = [p.z for p in accepted]
    times = sorted(p.observed_at for p in accepted)
    summary = SurveySummary(
        total_rows=len(parsed.rows),
        accepted_count=len(accepted),
        rejected_count=len(rejected),
        flagged_outlier_count=len(outliers),
        outlier_check=outlier_state,
        reason_counts=tuple(sorted(reason_counts.items())),
        fix_type_counts=tuple(sorted(Counter(p.fix_type for p in accepted).items())),
        bbox=(
            (
                min(p.x for p in accepted),
                min(p.y for p in accepted),
                max(p.x for p in accepted),
                max(p.y for p in accepted),
            )
            if accepted
            else None
        ),
        z_min=min(zs) if zs else None,
        z_max=max(zs) if zs else None,
        z_mean=(sum(zs) / len(zs)) if zs else None,
        z_median=_median(zs) if zs else None,
        max_horizontal_accuracy_m=max((p.horizontal_accuracy_m for p in accepted), default=None),
        max_vertical_accuracy_m=max((p.vertical_accuracy_m for p in accepted), default=None),
        observed_from=times[0] if times else None,
        observed_to=times[-1] if times else None,
    )
    return SurveyIntakeResult(
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        outliers=outliers,
        file_issues=tuple(file_issues),
        summary=summary,
        crs=accepted[0].crs if accepted else None,
        vertical_datum=accepted[0].vertical_datum if accepted else None,
        base_station_ids=tuple(sorted({p.base_station_id for p in accepted if p.base_station_id})),
        digest=digest_points(accepted),
        source_format=parsed.source_format,
        config=cfg,
    )


def import_survey_file(
    content: str | Mapping,
    source_format: str,
    *,
    config: SurveyValidationConfig | None = None,
    unit_conversions: Mapping[str, float] | None = None,
) -> SurveyIntakeResult:
    """Convenience: parse (``"csv"`` | ``"geojson"``) then validate."""
    fmt = source_format.strip().lower()
    if fmt == "csv":
        if not isinstance(content, str):
            raise TypeError("CSV content must be text")
        parsed = parse_csv(content, unit_conversions=unit_conversions)
    elif fmt in ("geojson", "json"):
        parsed = parse_geojson(content, unit_conversions=unit_conversions)
    else:
        raise ValueError(f"unsupported survey file format: {source_format!r}")
    return validate_survey(parsed, config)


# ─── IDW gridding ────────────────────────────────────────────────────────────


def grid_idw(
    result: SurveyIntakeResult,
    *,
    cell_size_m: float,
    search_radius_m: float,
    power: float = 2.0,
    min_points_per_cell: int = 1,
    max_points_per_cell: int | None = None,
    exclude_flagged_outliers: bool = False,
    extent: tuple[float, float, float, float] | None = None,
    max_cells: int = DEFAULT_MAX_GRID_CELLS,
) -> dict:
    """Inverse-distance-weighted grid of the accepted set → plain data.

    Grid geometry: ``(origin_x, origin_y)`` is the south-west corner; row ``r``
    increases northward and column ``c`` eastward; the value of cell ``(r, c)`` is
    interpolated at its centre ``(origin_x + (c + 0.5)·cell, origin_y + (r + 0.5)·cell)``.
    A cell with fewer than ``min_points_per_cell`` points within ``search_radius_m``
    of its centre is ``None`` (no data) — never 0. Flagged outliers are included
    unless ``exclude_flagged_outliers`` is set, and any exclusion is listed in the
    output. Values are rounded to µm before digesting.
    """
    if not result.ok:
        raise ValueError("refusing to grid a survey with file-level issues")
    for name, value in (
        ("cell_size_m", cell_size_m),
        ("search_radius_m", search_radius_m),
        ("power", power),
    ):
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a positive finite number")
    if min_points_per_cell < 1:
        raise ValueError("min_points_per_cell must be >= 1")
    if max_points_per_cell is not None and max_points_per_cell < min_points_per_cell:
        raise ValueError("max_points_per_cell must be >= min_points_per_cell")

    flagged = {f.point_id for f in result.outliers}
    excluded = sorted(flagged) if exclude_flagged_outliers else []
    pts = [p for p in result.accepted if not (exclude_flagged_outliers and p.point_id in flagged)]
    if not pts:
        raise ValueError("no points left to grid")

    if extent is None:
        min_x, min_y = min(p.x for p in pts), min(p.y for p in pts)
        max_x, max_y = max(p.x for p in pts), max(p.y for p in pts)
    else:
        min_x, min_y, max_x, max_y = (float(v) for v in extent)
        if not (max_x >= min_x and max_y >= min_y):
            raise ValueError("extent must be (min_x, min_y, max_x, max_y)")
    origin_x = math.floor(min_x / cell_size_m) * cell_size_m
    origin_y = math.floor(min_y / cell_size_m) * cell_size_m
    cols = math.floor((max_x - origin_x) / cell_size_m) + 1
    rows = math.floor((max_y - origin_y) / cell_size_m) + 1
    if rows * cols > max_cells:
        raise ValueError(f"grid of {rows}x{cols} cells exceeds max_cells={max_cells}")

    xy = [(p.x, p.y) for p in pts]
    index = _GridIndex(xy, search_radius_m)
    z_grid: list[list[float | None]] = []
    filled = 0
    for r in range(rows):
        cy = origin_y + (r + 0.5) * cell_size_m
        row_vals: list[float | None] = []
        for c in range(cols):
            cx = origin_x + (c + 0.5) * cell_size_m
            near = index.within(cx, cy, search_radius_m)
            if max_points_per_cell is not None:
                near = near[:max_points_per_cell]
            if len(near) < min_points_per_cell:
                row_vals.append(None)
                continue
            if near[0][0] <= 1e-18:  # a sample sits on the cell centre
                value = pts[near[0][1]].z
            else:
                num = den = 0.0
                for d2, i in near:
                    w = 1.0 / (d2 ** (power / 2.0))
                    num += w * pts[i].z
                    den += w
                value = num / den
            row_vals.append(round(value, _Z_ROUND_DECIMALS))
            filled += 1
        z_grid.append(row_vals)

    grid = {
        "schema": GRID_SCHEMA_VERSION,
        "origin_x": origin_x,
        "origin_y": origin_y,
        "cell_size_m": float(cell_size_m),
        "rows": rows,
        "cols": cols,
        "z": z_grid,
        "crs": result.crs,
        "vertical_datum": result.vertical_datum,
        "origin_corner": "south_west",
        "row_axis": "north",
        "method": "idw",
        "power": float(power),
        "search_radius_m": float(search_radius_m),
        "min_points_per_cell": min_points_per_cell,
        "max_points_per_cell": max_points_per_cell,
        "points_digest": result.digest,
        "points_used": len(pts),
        "excluded_outlier_ids": excluded,
        "filled_cells": filled,
        "nodata_cells": rows * cols - filled,
    }
    blob = json.dumps(grid, sort_keys=True, separators=(",", ":"), allow_nan=False)
    grid["digest"] = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return grid


def shared_check_points(survey: SurveyIntakeResult, checks: SurveyIntakeResult) -> bool:
    """Identify reused point IDs or survey locations across two aligned intakes."""
    tolerance = max(survey.config.coincident_tolerance_m, checks.config.coincident_tolerance_m)
    ids = {p.point_id for p in survey.accepted}
    locations = _GridIndex([(p.x, p.y) for p in survey.accepted], tolerance)
    return any(p.point_id in ids or locations.within(p.x, p.y, tolerance) for p in checks.accepted)
