"""Productivity Zones AI (V60) — deterministic zoning proposal engine.

This module proposes management/productivity zones from an already confirmed field
boundary or bbox plus available historical imagery/soil/weather context. It does not
persist zones; saving zones is a separate high-risk approval action.
"""

from __future__ import annotations

import math
from typing import Any

try:
    from .field_boundary_ai import normalize_bbox
except ImportError:  # direct spec import used by legacy unit guards
    from services.ai_agronomist.field_boundary_ai import normalize_bbox  # type: ignore


_CLASSES = ("high", "medium", "low")
# What the engine can divide a field by: image layers. It reads no soil, weather or yield here.
SUPPORTED_BASES = ("multi_index", "ndvi")
_LABELS_AR = {"high": "إنتاجية مرتفعة", "medium": "إنتاجية متوسطة", "low": "إنتاجية منخفضة"}


def _as_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def bbox_from_polygon(geometry: dict[str, Any] | None) -> list[float] | None:
    """Extract bbox from a GeoJSON Polygon/MultiPolygon-like object."""
    if not isinstance(geometry, dict):
        return None
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    points: list[list[Any]] = []
    if gtype == "Polygon" and isinstance(coords, list):
        for ring in coords:
            if isinstance(ring, list):
                points.extend(p for p in ring if isinstance(p, list) and len(p) >= 2)
    elif gtype == "MultiPolygon" and isinstance(coords, list):
        for poly in coords:
            if isinstance(poly, list):
                for ring in poly:
                    if isinstance(ring, list):
                        points.extend(p for p in ring if isinstance(p, list) and len(p) >= 2)
    if not points:
        return None
    lons = [_as_float(p[0]) for p in points]
    lats = [_as_float(p[1]) for p in points]
    if any(v is None for v in lons + lats):
        return None
    return normalize_bbox([min(lons), min(lats), max(lons), max(lats)])  # type: ignore[arg-type]


def _source_count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _capture_days(block: Any) -> int:
    """Distinct capture days of one indicator."""
    dates = block.get("dates") if isinstance(block, dict) else None
    days = set()
    for item in dates if isinstance(dates, list) else []:
        for value in (
            [item]
            if isinstance(item, str)
            else [item.get("date"), item.get("acquisition_date"), item.get("acquisition_datetime")]
            if isinstance(item, dict)
            else []
        ):
            if isinstance(value, str) and value:
                days.add(value[:10])
                break
    return len(days)


def _timeline_strength(context: dict[str, Any] | None) -> tuple[int, list[str]]:
    """How many days the field was seen on, and the indicators the history lists.

    ``total_dates`` counts index records: six indices of one image are six. Days are counted on
    NDVI, the layer the zones are ordered by, so listing another index adds no evidence.
    """
    ctx = context if isinstance(context, dict) else {}
    imagery = ctx.get("imagery_timeline") if isinstance(ctx.get("imagery_timeline"), dict) else ctx
    per_indicator = imagery.get("per_indicator")
    if isinstance(per_indicator, dict):
        total = _capture_days(per_indicator.get("ndvi"))
        ndvi = per_indicator.get("ndvi")
        if isinstance(ndvi, dict) and _source_count(ndvi.get("dates_omitted_by_budget")):
            # Dates cut from a large pack are still days seen, never more than the pack declares.
            total = min(
                total + _source_count(ndvi["dates_omitted_by_budget"]),
                _source_count(imagery.get("unique_scene_dates")),
            )
    elif imagery.get("unique_scene_dates") is not None:
        total = _source_count(imagery.get("unique_scene_dates"))
    else:
        total = _source_count(imagery.get("total_dates"))
    drivers = ["historical_index_timeline"] if total else ["geometry_only_fallback"]
    if isinstance(per_indicator, dict):
        for key in ("ndvi", "ndmi", "evi", "savi"):
            val = per_indicator.get(key)
            if isinstance(val, dict) and _source_count(val.get("total")):
                drivers.append(key)
    return total, drivers[:5]


def with_proposed_outlines(
    params: dict[str, Any], proposed: list[dict[str, Any]]
) -> dict[str, Any]:
    """``params`` whose zones without an outline take it from the zone proposed in this answer.

    A zone is matched by its id and by whatever else is stated of it. When it could be more than
    one (two proposals reuse the same ids) it is left as sent, and the planner reports it.
    """
    key = next((k for k in ("zones", "productivity_zones") if params.get(k)), None)
    if key is None or not isinstance(params[key], list):
        return params

    def outlined(zone: Any) -> Any:
        if not isinstance(zone, dict) or zone.get("geometry") or zone.get("bbox"):
            return zone
        stated = {k: v for k, v in zone.items() if v is not None}
        same = [
            p
            for p in proposed
            if stated.get("zone_id") == p["zone_id"]
            and all(
                stated.get(k, p[k]) == p[k]
                for k in ("productivity_class", "area_ha", "ndvi_centroid")
            )
        ]
        if not same or any(p["geometry"] != same[0]["geometry"] for p in same):
            return zone
        return {**same[0], **stated, "geometry": same[0]["geometry"]}

    return {**params, key: [outlined(zone) for zone in params[key]]}


def propose_productivity_zones(
    params: dict[str, Any],
    *,
    field_id: str | None = None,
    evidence_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a safe productivity-zone proposal.

    Accepted inputs:
    - boundary: GeoJSON Polygon/MultiPolygon, preferred after v59 confirmation
    - bbox: fallback [lon_min, lat_min, lon_max, lat_max]
    - zone_count: optional 2..5, default 3
    - basis: ndvi|multi_index, default multi_index. Any other is refused, not replaced:
      ``basis_requested`` is what was asked, ``basis`` what the zones were made from.
    """
    bbox = bbox_from_polygon(params.get("boundary") if isinstance(params, dict) else None)
    if bbox is None:
        bbox = normalize_bbox(params.get("bbox") if isinstance(params, dict) else None)
    # عدد المناطق: صريح من المستخدم (يُحترَم) أو تلقائيّ (FPI/NCE) عند العنقدة الحقيقيّة.
    explicit_zone_count = params.get("zone_count") if isinstance(params, dict) else None
    try:
        zone_count = int(explicit_zone_count) if explicit_zone_count is not None else 3
    except (TypeError, ValueError):
        zone_count = 3
        explicit_zone_count = None
    zone_count = min(5, max(2, zone_count))
    basis = str(params.get("basis") or "multi_index").strip().lower()
    if basis not in SUPPORTED_BASES:
        return {
            "field_id": field_id,
            "basis_requested": basis[:40],
            "basis": None,
            "supported_bases": list(SUPPORTED_BASES),
            "method": "insufficient_data",
            "status": "insufficient_data",
            "reason_codes": ["zoning_basis_not_supported"],
            "productivity_zones": [],
            "confidence": None,
            "requires_user_confirmation": True,
            "persistence": "proposal_only_until_user_confirms",
            "next_step": "choose_a_supported_basis",
        }

    total_dates, drivers = _timeline_strength(evidence_context)
    base_conf = 0.58 + min(total_dates, 24) * 0.008

    # V60.1 — real NDVI-driven zoning when a grid is available (opt-in); else strips.
    # V60.3 — multi-index zoning (NDVI + NDMI/RECI/MSAVI/slope) when co-registered aux
    # grids are supplied and basis is not explicitly "ndvi" (Management Zone Analyst:
    # multi-variable clustering, not NDVI-only). Aux is fail-safe: misaligned ⇒ NDVI-only.
    from .productivity_zones_clustering import (
        MIN_FIELD_SHARE,
        WHOLE_FIELD_SHARE,
        extract_aux_grids,
        extract_ndvi_grid,
        indicator_sources,
        ndvi_grid_exceeds_cap,
        zones_from_ndvi_grid,
    )

    grid = extract_ndvi_grid(params, evidence_context)
    from .zoning_grid_geometry import GridGeometryError, ZoningGridGeometry

    georef = None
    spatial_error = None
    if grid:
        try:
            georef = ZoningGridGeometry(
                grid, params, evidence_context, bbox, params.get("boundary")
            )
            grid = georef.masked_grid(grid)
        except ImportError:
            spatial_error = "grid_geometry_runtime_unavailable"
        except GridGeometryError as exc:
            spatial_error = str(exc)
    if bbox is None and (not grid or spatial_error == "missing_or_invalid_boundary"):
        return {
            "field_id": field_id,
            "productivity_zones": [],
            "requires_user_confirmation": True,
            "error": "missing_or_invalid_boundary",
            "method": "insufficient_data",
            "status": "insufficient_data",
        }
    aux_grids = (
        extract_aux_grids(params, evidence_context, ndvi_grid=grid) if basis != "ndvi" else None
    )
    # عدد صريح ⇒ يُحترَم؛ غيابه ⇒ k=None فيختار FPI/NCE الأمثل. + تنعيم تجاور مكانيّ.
    k_arg = zone_count if explicit_zone_count is not None else None
    clustered = (
        zones_from_ndvi_grid(
            grid, [0, 0, georef.cols, georef.rows], k_arg, smooth=True, aux_grids=aux_grids
        )
        if georef is not None and not spatial_error
        else None
    )
    placed = [
        (z, spatial)
        for z in (clustered["zones"] if clustered else [])
        if (spatial := georef.zone(z["geometry"])) is not None
    ]
    # What the zones really cover: the grid's outline covers the field even where it is empty.
    field_share = None
    if placed and all(spatial[2] is not None for _z, spatial in placed):
        field_share = round(min(1.0, sum(spatial[2] for _z, spatial in placed)), 3)
        if field_share < MIN_FIELD_SHARE:
            spatial_error, clustered = "too_little_of_the_field_classified", None
    if clustered:
        feature_names = clustered.get("feature_names") or ["ndvi"]
        sources = indicator_sources(params, evidence_context, feature_names)
        is_multi = len(feature_names) > 1
        # Layers count when they shaped the zones, not when the history merely lists them.
        confidence = round(max(0.42, min(base_conf + (0.04 if is_multi else 0.0), 0.86)), 2)
        cl_conf = round(
            max(0.42, min(confidence + 0.05 * clustered["cluster_separability"], 0.92)), 2
        )
        moved_low = clustered["smoothing"]["low_cells_moved_to_another_class"]
        cl_method = "multi_index_kmeans_clustering" if is_multi else "ndvi_kmeans_clustering"
        # وسوم مُوجِّهة صادقة: تعكس الميزات الفعليّة المستعملة (ndmi/reci/msavi/slope) لا مجرّد تسمية.
        driver_tag = "multi_index_grid_kmeans" if is_multi else "ndvi_grid_kmeans"
        cl_drivers = [driver_tag, *feature_names[1:], *drivers][:5]
        cl_zones = [
            {
                "zone_id": z["zone_id"],
                "productivity_class": z["productivity_class"],
                "label_ar": _LABELS_AR[z["productivity_class"]],
                "zoning_method": cl_method,
                "score": z["score"],
                "feature_names": feature_names,
                "indicator_sources": sources,
                "ndvi_centroid": z["ndvi_centroid"],
                "confidence": cl_conf,
                "area_ha": spatial[1],
                "geometry": spatial[0],
                "drivers": cl_drivers,
                "recommended_use": "soil_sampling_stratum"
                if z["productivity_class"] != "medium"
                else "baseline_management",
            }
            for z, spatial in placed
        ]
        return {
            "field_id": field_id,
            "basis_requested": basis,
            "basis": "multi_index" if is_multi else "ndvi",
            "method": cl_method,
            "feature_names": feature_names,
            "indicator_sources": sources,
            "status": "proposal",
            "grid_bbox": georef.bbox,
            "grid_bbox_source": georef.source,
            "grid_crs": georef.crs,
            "grid_input_source": georef.owner,
            "grid_georeferencing_verified": not georef.declared,
            "grid_footprint_field_coverage": georef.field_coverage,
            "classified_field_share": field_share,
            "layers_left_out": clustered["layers_left_out"],
            "confidence_method": "heuristic_input_support_not_probability",
            "confidence_is_probability": False,
            "limitations": [
                "single_grid_not_multiseason_yield",
                *(["caller_grid_georeferencing_required"] if georef.declared else []),
                *(
                    ["part_of_the_field_not_classified"]
                    if field_share is not None and field_share < WHOLE_FIELD_SHARE
                    else ["share_of_the_field_not_measured"]
                    if field_share is None
                    else []
                ),
                *(["some_layers_left_out"] if clustered["layers_left_out"] else []),
                *(["smoothing_merged_some_low_cells"] if moved_low else []),
                *(["zones_not_smoothed"] if not clustered["spatially_smoothed"] else []),
                *(
                    ["fewer_zones_than_requested"]
                    if explicit_zone_count is not None and clustered["k_effective"] < zone_count
                    else []
                ),
            ],
            "source_evidence_dates": total_dates,
            "cluster_separability": clustered["cluster_separability"],
            "ndvi_centroids": clustered["ndvi_centroids"],
            "k_effective": clustered["k_effective"],
            "zone_count_source": "user_specified"
            if explicit_zone_count is not None
            else "auto_fpi_nce",
            "zone_count_recommendation": clustered.get("zone_count_recommendation"),
            "spatially_smoothed": clustered.get("spatially_smoothed", False),
            "smoothing": clustered["smoothing"],
            "productivity_zones": cl_zones,
            "requires_user_confirmation": True,
            "persistence": "proposal_only_until_user_confirms",
            "next_step": "v61_soil_sampling_planner",
        }

    return {
        "field_id": field_id,
        "basis_requested": basis,
        "basis": None,
        "method": "insufficient_data",
        "status": "insufficient_data",
        "reason_codes": [spatial_error or "usable_indicator_grid_required"]
        + (
            ["indicator_grid_exceeds_size_cap"]
            if ndvi_grid_exceeds_cap(params, evidence_context)
            else []
        ),
        "source_evidence_dates": total_dates,
        **({"classified_field_share": field_share} if field_share is not None else {}),
        "productivity_zones": [],
        "confidence": None,
        "requires_user_confirmation": True,
        "persistence": "proposal_only_until_user_confirms",
        "next_step": "acquire_valid_indicator_grid",
    }
