"""The zoning tool and its readiness check must see one observation."""

import pytest

from services.ai_agronomist.evidence_contract import evaluate_machine_readiness
from services.ai_agronomist.runtime_evidence import (
    pack_ndvi_grid_evidence,
    zoning_evidence_context,
)

pytestmark = pytest.mark.unit


def context():
    return {
        "field_id": "plot",
        "tenant_id": "farm",
        "ndvi_grid": [[0.1]],
        "imagery_timeline": {
            "ndvi_grid": [[0.8]],
            "ndvi_grid_quality": {
                "scene_id": "nested",
                "coverage_ratio": 0.9,
                "valid_pixel_ratio": 0.95,
            },
        },
    }


def test_grid_and_scene_are_from_the_same_observation():
    pack = context()
    ev = pack_ndvi_grid_evidence(pack)
    assert ev["grid"]["values"] == zoning_evidence_context(pack)["ndvi_grid"] == [[0.8]]
    assert ev["scene_id"] == "nested"
    assert pack["ndvi_grid"] == [[0.1]]


@pytest.mark.parametrize("bad", [[], [[]], "invalid", [[1], [1, 2]]])
def test_invalid_nested_observation_cannot_borrow_flat_pixels(bad):
    pack = context()
    pack["imagery_timeline"]["ndvi_grid"] = bad
    assert pack_ndvi_grid_evidence(pack) is None


def test_flat_grid_cannot_inherit_an_unrelated_scene():
    pack = context()
    del pack["imagery_timeline"]["ndvi_grid"]
    ev = pack_ndvi_grid_evidence(pack)
    assert ev["grid"]["values"] == [[0.1]]
    assert ev["scene_id"] is None
    assert ev["quality"]["valid_pixel_ratio"] is None
    assert not evaluate_machine_readiness(ev, zoning_method="ndvi_kmeans_clustering")[
        "machine_ready"
    ]
