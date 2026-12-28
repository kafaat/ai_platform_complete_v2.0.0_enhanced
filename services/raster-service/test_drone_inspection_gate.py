"""Neither zero cloud nor caller-supplied flags constitute a drone inspection."""

import pytest
from raster_indices_evidence import assess_layer


@pytest.mark.unit
@pytest.mark.parametrize("key", ["source_format", "satellite", "source", "provider"])
@pytest.mark.parametrize("label", [" Drone ", "DRONE_ORTHOMOSAIC", "drone-orthomosaic"])
def test_unverified_drone_is_withheld(key, label):
    layer = {
        "index": "ndvi",
        "field_coverage": {"valid_pixel_ratio": 0.99},
        "valid_pixel_ratio": 0.9,
        "quality_score": 1.0,
        "cloud_pct": 0.0,
        "inspection_verified": True,
        "cloud_mask_applied": True,
        "qa_mask_version": "claimed",
    }
    assert assess_layer(layer)["sufficient"]
    result = assess_layer({**layer, key: label})
    assert not result["sufficient"]
    assert "drone_inspection_unverified" in result["reasons"]
