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


def test_one_index_handed_over_twice_is_one_measurement():
    ndvi = IndexReading("ndvi", 0.8, 0.1, 1, "optical")
    rvi = IndexReading("rvi", 0.2, 0.1, 1, "sar")
    assert fuse_health([ndvi, ndvi, ndvi, rvi], 0) == fuse_health([ndvi, rvi], 0)
    newer = IndexReading("ndvi", 0.4, 0.1, 1, "optical")
    assert fuse_health([ndvi, rvi, newer], 0).fused_value == pytest.approx(0.3)


def test_no_weight_goes_to_a_radar_that_is_not_there():
    ndvi = IndexReading("ndvi", 0.8, 0.01, 1, "optical")
    rvi = IndexReading("rvi", 0.8, 0.01, 1, "sar")
    clear, clouded = fuse_health([ndvi], 0), fuse_health([ndvi], 60)
    assert clear.confidence.value == "high" and clear.notes == []
    assert clouded.confidence.value == "medium", "the picture alone cannot be sure under a cloud"
    assert "لا رادار" in clouded.notes[0] and "تحويل" not in clouded.notes[0]
    unsure = IndexReading("ndvi", 0.8, 0.3, 1, "optical")
    assert fuse_health([unsure], 0).confidence.value == "low"
    assert fuse_health([unsure], 60).confidence.value == "low", "a cloud makes nothing surer"
    with_radar = fuse_health([ndvi, rvi], 60)
    assert with_radar.confidence.value == "high" and "تحويل الوزن إلى SAR" in with_radar.notes[0]
