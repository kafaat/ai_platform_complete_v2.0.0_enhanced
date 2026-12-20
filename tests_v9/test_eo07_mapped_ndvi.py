"""EO-07: raster-to-advisor evidence remains on the original common support."""

import importlib.util
from pathlib import Path

import pytest

from shared.field_change_summary import (
    InsufficientObservations,
    mapped_ndvi_evidence,
    summarize_field_change,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def pair():
    path = Path(__file__).resolve().parents[1] / "services/raster-service/change_detection.py"
    spec = importlib.util.spec_from_file_location("eo07_change", path)
    kernel = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kernel)
    points = [
        {"date": "2026-03-01", "mean": 0.6, "cloud_pct": 5},
        {"date": "2026-03-08", "mean": 0.4, "cloud_pct": 4},
    ]
    summary = summarize_field_change(points, field_id="f", tenant_id="t")
    result = kernel.detect_change(
        [[0.8, None], [0.6, 0.4]], [[0.4, 0.9], [0.45, 0.4]], index="ndvi"
    )
    result.update(
        field_id="f",
        date_a="2026-03-01",
        date_b="2026-03-08",
        available=True,
        real_data=True,
        grid_identity={
            "crs": "EPSG:32638",
            "geometry_revision": 9,
            "rows": 2,
            "cols": 2,
            "transform": [10, 2, 400000, 1, -10, 1600000],
        },
    )
    return summary, result


def test_native_cell_centres_and_common_mask(pair):
    mapped = mapped_ndvi_evidence(*pair)
    assert mapped["change_grid"] == [[-2, None], [-1, 0]]
    assert mapped["common_valid_cells"] == 3
    assert mapped["declining_cells"] == 2
    assert mapped["inspection_points"][0]["xy"] == [400006, 1599995.5]
    assert mapped["inspection_points"][1]["xy"] == [400008, 1599985.5]
    assert mapped["grid_identity"]["crs"] == "EPSG:32638"
    assert not {"cause", "diagnosis", "irrigation", "area_ha"}.intersection(mapped)


@pytest.mark.parametrize(
    "bad",
    [
        {"tenant_id": "x"},
        {"field_id": "x"},
        {"date_a": "2025-01-01"},
        {"real_data": False},
        {"available": False},
        {"status": "not_assessable"},
        {"cloud_warning": True},
        {"grid_identity": None},
        {"valid_pixels": 4},
        {"verdict_withheld": True},
        {"change_grid": [[-2, 1], [-1, 0]]},
        {"delta_grid": [[float("nan"), None], [-0.15, 0]]},
    ],
)
def test_refuse_unusable_maps(pair, bad):
    summary, change = pair
    with pytest.raises(InsufficientObservations):
        mapped_ndvi_evidence(summary, {**change, **bad})


def test_singular_identity(pair):
    summary, change = pair
    change["grid_identity"]["transform"] = [1, 2, 0, 2, 4, 0]
    with pytest.raises(InsufficientObservations):
        mapped_ndvi_evidence(summary, change)


@pytest.mark.parametrize(
    "key,value",
    [
        ("cloud_pct", -5),
        ("cloud_pct", float("nan")),
        ("cloud_pct", float("-inf")),
        ("cloud_pct", True),
        ("mean", 23),
        ("mean", -1.01),
        ("mean", "inf"),
        ("mean", float("nan")),
        ("mean", True),
        ("mean", "not_numeric"),
    ],
)
def test_bad_input_never_counts_as_an_observation(key, value):
    points = [
        {"date": "2026-03-01", "mean": 0.6, "cloud_pct": 5},
        {"date": "2026-03-08", "mean": 0.7, "cloud_pct": 0, key: value},
    ]
    with pytest.raises(InsufficientObservations):
        summarize_field_change(points, field_id="f", tenant_id="t", index="NDVI")


def test_ndvi_range_does_not_apply_to_temperature():
    points = [
        {"date": "2026-03-01", "mean": 23, "cloud_pct": 30},
        {"date": "2026-03-08", "mean": 24, "cloud_pct": 0},
    ]
    assert summarize_field_change(points, field_id="f", tenant_id="t", index="lst")["delta"] == 1
