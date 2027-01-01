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


@pytest.mark.parametrize("grid", [[], [[]], [[0.7], [0.2, 0.4]]])
def test_invalid_current_observation_displaces_cached_readiness(grid):
    from services.ai_agronomist.ai_evidence_runtime import _build_agent_tool_fetcher
    from tests_v9.test_evidence_contract_v62_3 import _OWNER_LAB, _lab_zones_params

    pack = context()
    pack["approved_soil_lab"] = _OWNER_LAB
    pack["ndvi_grid_evidence"] = pack_ndvi_grid_evidence(pack)
    pack["imagery_timeline"]["ndvi_grid"] = grid
    tools = _build_agent_tool_fetcher(
        field_state={"field_id": "plot"}, ai_pack=pack, annotations={}
    )
    result = tools("generate_vra_prescription", _lab_zones_params())
    quality = result["readiness_gate"]["raster_quality"]
    assert not (quality and quality["machine_ready"])
    assert not result["ready_for_machine_export"]
    assert pack["ndvi_grid_evidence"]["scene_id"] == "nested"


def test_zoning_does_not_forward_cached_evidence_for_an_invalid_observation(monkeypatch):
    from services.ai_agronomist import ai_evidence_runtime as runtime

    pack = context()
    cached = pack_ndvi_grid_evidence(pack)
    pack["ndvi_grid_evidence"] = cached
    pack["imagery_timeline"]["ndvi_grid"] = [[]]
    seen = []
    propose = runtime.propose_productivity_zones

    def capture(*args, **kwargs):
        seen.append(kwargs["evidence_context"])
        return propose(*args, **kwargs)

    monkeypatch.setattr(runtime, "propose_productivity_zones", capture)
    tools = runtime._build_agent_tool_fetcher(
        field_state={"field_id": "plot"}, ai_pack=pack, annotations={}
    )
    result = tools("generate_productivity_zones", {"bbox": [44, 16, 45, 17], "zone_count": 3})
    assert len(seen) == 1 and "ndvi_grid_evidence" not in seen[0]
    assert not result["productivity_zones"]
    assert pack["ndvi_grid_evidence"] is cached
