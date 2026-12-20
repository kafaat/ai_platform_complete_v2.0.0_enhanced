"""Fusion must preserve inputs and never score missing evidence."""

import pytest
from core.engines.fusion import IndexReading, fuse_health


def test_repeated_fusion_does_not_accumulate_cloud_penalties():
    readings = [
        IndexReading("ndvi", 0.8, 0.1, 1, "optical"),
        IndexReading("rvi", 0.2, 0.1, 1, "sar"),
    ]
    first = fuse_health(readings, 50)
    assert first == fuse_health(readings, 50)
    assert first.fused_value == 0.255
    assert first.weights == {"ndvi": 0.0909, "rvi": 0.9091}
    assert [r.weight for r in readings] == [1, 1]
    assert fuse_health(readings, 0).fused_value == 0.5


@pytest.mark.parametrize("weights", [[], [0], [0, 0], [1, -0.5], [float("inf")], [float("nan")]])
def test_no_fusion_without_valid_effective_weights(weights):
    readings = [IndexReading(str(i), 0.7, 0.1, w, "sar") for i, w in enumerate(weights)]
    with pytest.raises(ValueError, match="INSUFFICIENT_EVIDENCE"):
        fuse_health(readings, 20)


@pytest.mark.parametrize(
    "attribute,bad", [("value", float("nan")), ("sigma", -0.1), ("sigma", float("inf"))]
)
def test_invalid_measurement_or_uncertainty(attribute, bad):
    reading = IndexReading("ndvi", 0.7, 0.1, 1, "optical")
    setattr(reading, attribute, bad)
    with pytest.raises(ValueError, match="INSUFFICIENT_EVIDENCE"):
        fuse_health([reading], 0)
