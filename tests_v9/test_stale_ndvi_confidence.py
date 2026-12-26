"""E16/E17: discarded NDVI must still count in fusion and in the stale penalty."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_stale_ndvi_reduces_confidence_without_feeding_crop_truth(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    from core.agronomic_state_engine import SignalInput, compose_field_state

    now = datetime.now(UTC)
    lab = SignalInput(source="soil_ec", value=1.0, observed_at=now.isoformat())

    def with_ndvi(days, current):
        ndvi = SignalInput(
            source="ndvi",
            value=0.71,
            observed_at=(now - timedelta(days=days)).isoformat(),
            current=current,
        )
        return compose_field_state("field-1", [lab, ndvi])

    baseline = compose_field_state("field-1", [lab])
    fresh = with_ndvi(1, True)
    stale = with_ndvi(30, False)
    assert baseline.confidence == "high"
    assert fresh.confidence == "medium"
    assert stale.operational_truths == baseline.operational_truths
    assert "ndvi (not current)" in stale.missing_signals
    assert [
        item["sources"] for item in stale.contradictions if item["type"] == "stale_observation"
    ] == [["ndvi"]]
    assert stale.confidence == "low"
