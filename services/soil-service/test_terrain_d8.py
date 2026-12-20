"""Hydrologic evidence and the legacy opt-out path of the soil P2 endpoint."""

import json
import math

import pytest
from p2_products import build_terrain_derivatives
from pydantic import ValidationError

from shared.contracts.soil import TerrainRequest

_PLANE = [[4, 3, 2, 1] for _ in range(3)]


def _product(dem, **kwargs):
    config = {
        "surface": "conditioned_dtm",
        "grid": "projected_square_m",
        "conditioning_reference": "survey-A",
        "nodata_m": None,
        "drainage_area_m2": 200,
        **kwargs,
    }
    request = TerrainRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        dem_version="v",
        cell_size_m=10,
        elevation_m=dem,
        hydrology=config,
    )
    product = build_terrain_derivatives(request)
    json.dumps(product.model_dump(mode="json"), allow_nan=False)
    return product


def test_plane_accumulation_area_threshold_and_twi_units():
    product = _product(_PLANE)
    evidence = product.provenance["hydrology"]
    assert product.algorithm_version == "terrain-v3-d8"
    assert product.provenance["unavailable"] == {"wadi_distance_m": "no_wadi_geometry"}
    assert evidence["flow_direction"] == [[1, 1, 1, 0]] * 3
    assert evidence["flow_accumulation_cells_including_self"] == [[1, 2, 3, 4]] * 3
    assert evidence["twi"][1][1] == pytest.approx(math.log(200))
    assert evidence["twi"][1][-1] is None
    assert len(product.drainage_paths) == 6
    assert product.drainage_paths[0] == {
        "from": [0, 1],
        "to": [0, 2],
        "contributing_area_m2": 200.0,
    }
    assert _product(_PLANE, drainage_area_m2=301).drainage_paths == []


def test_diagonal_distance_and_outlet_conservation():
    dem = [[6, 5, 4], [5, 4, 3], [4, 3, 2]]
    evidence = _product(dem).provenance["hydrology"]
    assert evidence["flow_direction"][1][1] == 2
    assert evidence["flow_accumulation_cells_including_self"][2][2] == 9
    assert evidence["twi"][1][1] == pytest.approx(math.log(20 * 10 * math.sqrt(2) / 2))
    # A larger vertical drop along a diagonal can still be less steep.
    dem[2][2] = 2.8
    assert _product(dem).provenance["hydrology"]["flow_direction"][1][1] == 1


@pytest.mark.parametrize("center", [0, 1])
def test_unresolved_interior_pit_or_flat_withholds_hydrology(center):
    product = _product([[1, 1, 1], [1, center, 1], [1, 1, 1]])
    evidence = product.provenance["hydrology"]
    assert evidence["status"] == "not_assessable"
    assert evidence["unresolved_cells"] == [[1, 1]]
    assert "twi" not in evidence
    assert product.provenance["unavailable"]["twi"] == "unresolved_interior_sinks_or_flats"
    assert product.drainage_paths == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"surface": "dsm"},
        {"grid": "degrees"},
        {"nodata_m": 2},
        {"drainage_area_m2": 0},
        {"conditioning_reference": "   "},
    ],
)
def test_bad_input_rejected(kwargs):
    with pytest.raises(ValidationError):
        _product(_PLANE, **kwargs)


def test_large_grid_is_rejected_before_routing():
    with pytest.raises(ValidationError, match="65536"):
        _product([[1] * 256] * 257)
