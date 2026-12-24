"""What was installed against what was designed (v320, ADR-0057). Pure: no database, no I/O.

A design is a stored irrigation specification (v185): a flat JSON object whose numeric keys carry
their unit in the name (``design_flow_lps``, ``length_m``). An as-built measurement of a design
quantity uses that key, so both numbers are in one unit. Nothing is rounded and no tolerance is
applied: whether a difference is acceptable is a person's decision, recorded as a reason.
"""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StringConstraints,
    model_validator,
)

EARTH_RADIUS_M = 6_371_008.8
MAX_POSITIONS = 5000

GEOMETRY_OF_KIND = {
    "well": ("Point",),
    "pump": ("Point",),
    "valve": ("Point",),
    "tank": ("Point", "Polygon"),
    "building": ("Point", "Polygon"),
    "pivot": ("Point", "Polygon"),
    "main_line": ("LineString",),
    "road": ("LineString",),
}


class Geometry(BaseModel):
    """A GeoJSON Point, LineString or Polygon in WGS84 longitude and latitude."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["Point", "LineString", "Polygon"]
    coordinates: list

    @model_validator(mode="after")
    def _positions(self):
        if self.type == "Point":
            lines = [[self.coordinates]]
        else:
            lines = [self.coordinates] if self.type == "LineString" else self.coordinates
        if not lines or not all(isinstance(line, list) for line in lines):
            raise ValueError("coordinates do not match the geometry type")
        if sum(map(len, lines)) > MAX_POSITIONS:
            raise ValueError("too many positions")
        for line in lines:
            if not all(map(_is_position, line)):
                raise ValueError("a position is [longitude, latitude] in WGS84 degrees")
            if self.type == "LineString" and len(line) < 2:
                raise ValueError("a line needs two positions")
            if self.type == "Polygon" and (len(line) < 4 or line[0] != line[-1]):
                raise ValueError("a polygon ring needs four positions and must close")
        return self


def _is_position(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(isinstance(n, int | float) and not isinstance(n, bool) for n in value)
        and all(map(math.isfinite, value))
        and abs(value[0]) <= 180
        and abs(value[1]) <= 90
    )


class Measurement(BaseModel):
    """One installed value. ``null`` says it was looked for and is not known."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    value: (
        StrictInt
        | StrictFloat
        | Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    )
    unit: str | None = Field(default=None, min_length=1, max_length=20)
    method: str | None = Field(default=None, min_length=1, max_length=200)


MeasurementKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,79}$")]
Measurements = Annotated[dict[MeasurementKey, Measurement], Field(max_length=100)]


def _number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def unit_errors(design: dict | None, measurements: dict[str, Measurement]) -> list[str]:
    """Measured keys whose unit is missing, or contradicts a design key that already fixes it."""
    design = design or {}
    return sorted(
        key
        for key, m in measurements.items()
        if (key in design and m.unit is not None)
        or (key not in design and _number(m.value) and m.unit is None)
    )


def compare(
    design: dict | None,
    measurements: dict[str, Measurement],
    geometry: dict | None,
    registered_geometry: dict | None,
) -> list[dict]:
    """Every numeric quantity of the design and every measured one, with its status.

    ``matches`` / ``differs`` need both values; ``as_built_unknown`` and ``design_unknown`` say
    which one is missing; ``not_in_design`` is a measured quantity the design does not name. The
    geometry is compared with the asset's registered one, because a v185 design holds none.
    """
    rows = []
    design = design or {}
    keys = {k for k, v in design.items() if _number(v)} | set(measurements)
    for key in sorted(keys):
        expected = design.get(key)
        measured = measurements[key].value if key in measurements else None
        row = {"key": key, "design": expected, "as_built": measured}
        if measured is None:
            row["status"] = "as_built_unknown"
        elif key not in design:
            row["status"] = "not_in_design"
        elif expected is None:
            row["status"] = "design_unknown"
        elif _number(expected) != _number(measured) or expected != measured:
            row["status"] = "differs"
            if _number(expected) and _number(measured):
                row["difference"] = measured - expected
                row["difference_pct"] = (
                    100 * (measured - expected) / abs(expected) if expected else None
                )
        else:
            row["status"] = "matches"
        rows.append(row)
    rows.append(_compare_geometry(geometry, registered_geometry))
    return rows


def _compare_geometry(geometry: dict | None, registered: dict | None) -> dict:
    row = {"key": "geometry", "compared_with": "registered_geometry"}
    if geometry is None:
        return row | {"status": "as_built_unknown"}
    if registered is None:
        return row | {"status": "register_unknown"}
    if geometry == registered:
        return row | {"status": "matches"}
    row["status"] = "differs"
    if geometry["type"] == registered["type"] == "Point":
        row["offset_m"] = round(distance_m(geometry["coordinates"], registered["coordinates"]), 2)
    return row


def distance_m(a: list, b: list) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def differences(comparison: list[dict]) -> list[dict]:
    return [row for row in comparison if row["status"] == "differs"]
