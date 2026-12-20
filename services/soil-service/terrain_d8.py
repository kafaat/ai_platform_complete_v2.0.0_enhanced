"""Modelled runoff screening on a supplied, conditioned square-cell DTM.

Strict descent makes the flow graph acyclic. A plateau or depression without
a downslope exit inside the grid cannot be silently assigned a drainage path.
"""

import math

from shared.contracts.soil import TerrainRequest

# East clockwise, including diagonals. Equal slopes keep the first candidate.
_D8 = ((0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1))


def route_d8(request: TerrainRequest) -> tuple[dict, list[dict]]:
    config = request.hydrology
    if config is None:
        raise ValueError("D8 requires a conditioned terrain request")
    z, size = request.elevation_m, request.cell_size_m
    height, width = len(z), len(z[0])
    cells = [(i, j) for i in range(height) for j in range(width)]
    direction = [[0] * width for _ in z]
    targets = {}
    unresolved = []
    for i, j in cells:
        best = 0.0
        for bit, (di, dj) in enumerate(_D8):
            a, b = i + di, j + dj
            if 0 <= a < height and 0 <= b < width:
                slope = (z[i][j] - z[a][b]) / (size * math.hypot(di, dj))
                if slope > best:
                    best = slope
                    targets[i, j] = (a, b, slope)
                    direction[i][j] = 1 << bit
        if not best and 0 < i < height - 1 and 0 < j < width - 1:
            unresolved.append([i, j])

    evidence = {
        "input": config.model_dump(mode="json"),
        "evidence_class": "modelled",
        "domain": "supplied_grid_only_no_external_inflow",
        "method": "D8_steepest_descent_east_clockwise_first_tie",
        "boundary": "edge_cells_without_lower_neighbour_are_outlets",
    }
    if unresolved:
        return {
            **evidence,
            "status": "not_assessable",
            "reason": "unresolved_interior_sinks_or_flats",
            "unresolved_cells": unresolved,
        }, []

    # Each cell supplies one unit of contributing area, including its own.
    counts = [[1] * width for _ in z]
    for i, j in sorted(targets, key=lambda cell: z[cell[0]][cell[1]], reverse=True):
        a, b, _ = targets[i, j]
        counts[a][b] += counts[i][j]

    wetness = [[None] * width for _ in z]
    segments = []
    for (i, j), (a, b, slope) in targets.items():
        area = counts[i][j] * size**2
        # Specific contributing area uses one cell width as contour length.
        # Undefined at outlets. Log differences avoid division overflow.
        wetness[i][j] = math.log(area / size) - math.log(slope)
        if area >= config.drainage_area_m2:
            segments.append({"from": [i, j], "to": [a, b], "contributing_area_m2": area})

    return {
        **evidence,
        "status": "assessed",
        "direction_codes": "E=1,SE=2,S=4,SW=8,W=16,NW=32,N=64,NE=128,outlet=0",
        "flow_direction": direction,
        "flow_accumulation_cells_including_self": counts,
        "twi": wetness,
        "twi_method": "ln(contributing_area_m2 / cell_size_m / gradient); null at outlets",
        "drainage_paths_format": "directed segments in zero-based row,column coordinates",
    }, segments
