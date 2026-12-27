"""Read-only field geometry and sowing-depth screening; never a VRA prescription.

Input geometry is WGS84 GeoJSON of persisted drawings. Planar Shapely topology
is used only for clipping/partitioning, not for area, distance or rate inference.
A field spanning the antimeridian is rejected (no misleading planar clip).
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from shapely.errors import GEOSException
from shapely.geometry import mapping, shape
from shapely.ops import unary_union

VERSION = "sowing-depth-spatial-advisory.v1"
MAX_ZONES = 250
MAX_VERTICES = 50000
# As much as saving a drawing allows (``drawing_features._validate_topology_postgis``); the 1 % is
# for the plain sphere below, against the ellipsoid used there.
OVERLAP_TOLERANCE_M2 = 1.0 * 1.01


def _square_metres(geometry) -> float:
    """Good enough to tell a drawing's slip from an overlap, and used for nothing else."""
    if geometry.is_empty:
        return 0.0
    return geometry.area * 111_320.0**2 * math.cos(math.radians(geometry.centroid.y))


def _polygon(raw: Any):
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, Mapping) or raw.get("type") not in {"Polygon", "MultiPolygon"}:
        raise ValueError("polygon_geometry_required")
    polygons = [raw.get("coordinates")] if raw["type"] == "Polygon" else raw.get("coordinates")
    if not isinstance(polygons, (list, tuple)) or not polygons:
        raise ValueError("empty_polygon")
    count = 0
    for polygon in polygons:
        if not isinstance(polygon, (list, tuple)) or not polygon:
            raise ValueError("invalid_polygon_rings")
        for ring in polygon:
            if not isinstance(ring, (list, tuple)) or len(ring) < 4 or ring[0] != ring[-1]:
                raise ValueError("invalid_polygon_ring")
            for point in ring:
                count += 1
                if count > MAX_VERTICES:
                    raise ValueError("geometry_vertex_limit")
                if (
                    not isinstance(point, (list, tuple))
                    or len(point) not in (2, 3)  # a height is dropped below
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in point)
                    or not -180 <= point[0] <= 180
                    or not -90 <= point[1] <= 90
                ):
                    raise ValueError("invalid_wgs84_position")
    flat = [[[point[:2] for point in ring] for ring in polygon] for polygon in polygons]
    result = shape({"type": "MultiPolygon", "coordinates": flat})
    if len(polygons) == 1:
        result = result.geoms[0]
    if (
        not result.is_valid
        or result.is_empty
        or result.area <= 0
        or result.bounds[2] - result.bounds[0] >= 180
    ):
        raise ValueError("invalid_or_unsupported_polygon")
    return result


def _area_only(geometry):
    """An edge touching the boundary must not become a depth-bearing zone."""
    if geometry.geom_type in {"Polygon", "MultiPolygon"} and geometry.area > 0:
        return geometry
    if geometry.geom_type == "GeometryCollection":
        return unary_union([_area_only(part) for part in geometry.geoms if part.area > 0])
    return unary_union([])


def _hold(reason: str) -> dict:
    return {
        "status": "hold",
        "reason": reason,
        "supported": False,
        "reference_range_mm": None,
        "candidate_range_mm": None,
        "recommended_depth_mm": None,
        "source": None,
        "input_source": None,
        "operational_eligible": False,
    }


def _feature(geometry, *, zone_id, zone_version, kind, screening) -> dict:
    if geometry.is_empty or not geometry.is_valid:
        raise ValueError("invalid_partition_geometry")
    # Closed allowlist: no accidental rate, equipment settings or executable defaults.
    props = {
        k: screening.get(k)
        for k in (
            "status",
            "reason",
            "supported",
            "reference_range_mm",
            "candidate_range_mm",
            "source",
            "source_scope",
            "input_source",
            "message_ar",
            "policy_version",
            "variety_status",
        )
    }
    props.update(
        zone_id=zone_id,
        zone_version=zone_version,
        kind=kind,
        unit="mm",
        advisory_only=True,
        operational_eligible=False,
        recommended_depth_mm=None,
    )
    return {
        "type": "Feature",
        "geometry": json.loads(json.dumps(mapping(geometry))),
        "properties": props,
    }


def build_sowing_depth_zones(
    field_geometry: Any,
    drawings: Sequence[Mapping],
    assessments: Mapping[str, Mapping],
    *,
    screen: Callable[..., dict],
    field_id: str,
    season_id: str | None,
    crop_id: str | None,
    context_hold: bool = False,
) -> dict:
    """Clip to the true boundary, hold exclusions/unassigned cells; reject ambiguous topology.

    ``screen`` is the same server-side crop-reference resolver as the scalar API.
    Assessments are explicit unverified manual observations, keyed to drawing version.
    NoData zones have no depth intervals, even when a crop card exists.
    """
    out = {
        "type": "FeatureCollection",
        "features": [],
        "policy_version": VERSION,
        "field_id": field_id,
        "season_id": season_id,
        "crop_id": crop_id,
        "advisory_only": True,
        "operational_eligible": False,
        "unit": "mm",
        "status": "hold",
    }
    if field_geometry is None:
        return {**out, "reason": "missing_field_boundary"}
    if len(drawings) > MAX_ZONES:
        raise ValueError("zone_limit")
    try:
        boundary = _polygon(field_geometry)
        seen: set[str] = set()
        zones = []
        exclusions = []
        for drawing in drawings:
            zone_id, version, kind = (
                drawing.get("zone_id"),
                drawing.get("version"),
                drawing.get("kind"),
            )
            if (
                not isinstance(zone_id, str)
                or not zone_id
                or zone_id in seen
                or type(version) is not int
                or version < 1
                or kind not in {"management-zone", "exclusion-zone"}
            ):
                raise ValueError("invalid_or_duplicate_drawing")
            seen.add(zone_id)
            clipped = _area_only(boundary.intersection(_polygon(drawing.get("geometry"))))
            if kind == "exclusion-zone":
                if not clipped.is_empty:
                    exclusions.append(clipped)
            else:
                zones.append((zone_id, version, clipped))
        by_id = {z[0]: z for z in zones}
        for zone_id, assessment in assessments.items():
            if (
                not isinstance(assessment, Mapping)
                or type(assessment.get("zone_version")) is not int
                or zone_id not in by_id
                or by_id[zone_id][1] != assessment.get("zone_version")
            ):
                raise ValueError("unknown_or_stale_zone_assessment")
            if by_id[zone_id][2].is_empty:
                raise ValueError("assessment_outside_field")
        exclusion = _area_only(unary_union(exclusions))
        claimed, placed = exclusion, []
        if not exclusion.is_empty:
            out["features"].append(
                _feature(
                    exclusion,
                    zone_id=None,
                    zone_version=None,
                    kind="exclusion-zone",
                    screening=_hold("excluded_area"),
                )
            )
        for zone_id, version, clipped in zones:
            clipped = _area_only(clipped.difference(exclusion))
            # Pair by pair: a zone may touch several neighbours by as much.
            if any(
                _square_metres(other.intersection(clipped)) > OVERLAP_TOLERANCE_M2
                for other in placed
            ):
                raise ValueError("overlapping_management_zones")
            placed.append(clipped)
            clipped = _area_only(clipped.difference(claimed))
            if clipped.is_empty:
                if zone_id in assessments:
                    raise ValueError("assessment_outside_eligible_zone")
                continue
            claimed = unary_union([claimed, clipped])
            assessment = assessments.get(zone_id)
            if context_hold or crop_id is None:
                result = _hold("crop_context_unresolved")
            elif assessment is None:
                result = _hold("missing_manual_assessment")
            elif (
                assessment.get("moisture_from_mm") is None
                or assessment.get("moisture_to_mm") is None
            ):
                result = _hold("missing_manual_moisture_interval")
            else:
                result = screen(
                    **{
                        k: assessment[k]
                        for k in (
                            "moisture_from_mm",
                            "moisture_to_mm",
                            "soil_texture",
                            "seedbed_risk",
                        )
                        if k in assessment
                    }
                )
            out["features"].append(
                _feature(
                    clipped,
                    zone_id=zone_id,
                    zone_version=version,
                    kind="management-zone",
                    screening=result,
                )
            )
        remaining = _area_only(boundary.difference(claimed))
        if not remaining.is_empty:
            out["features"].append(
                _feature(
                    remaining,
                    zone_id=None,
                    zone_version=None,
                    kind="unassigned",
                    screening=_hold("unassigned_area"),
                )
            )
        out["status"] = (
            "advisory_candidate"
            if any(f["properties"]["status"] == "advisory_candidate" for f in out["features"])
            else "hold"
        )
        return out
    except GEOSException as exc:
        raise ValueError("invalid_spatial_topology") from exc
