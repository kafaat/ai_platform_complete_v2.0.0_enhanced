"""Preserve source eligibility through normalization and field-state composition."""

from types import SimpleNamespace

import pytest
from core import field_intelligence_adapters as adapters
from core.agronomic_state_engine import compose_field_state
from core.field_intelligence_coordinator import CollectorResult, normalize_signals


def _state(**raw):
    return compose_field_state("field", normalize_signals(CollectorResult(raw=raw)))


@pytest.mark.parametrize("meta", [{}, {"cloud_cover": {"current": False}}])
def test_unbound_or_stale_cloud_cannot_shift_radar_weight(meta):
    own = {"current": True, "field_coverage": 0.95}
    sensing = {
        "ndvi": 0.7,
        "rvi": 0.2,
        "index_observations": {"ndvi": own, "rvi": own, **meta},
    }
    baseline = _state(sensing=sensing).operational_truths
    state = _state(sensing={**sensing, "cloud_cover": 90.0})
    assert state.operational_truths["crop_vigor"] == baseline["crop_vigor"]
    assert state.operational_truths["cloud_cover_pct"] is None
    assert "cloud_cover (not current)" in state.missing_signals


@pytest.mark.parametrize("cloud", [0.0, 90.0])
@pytest.mark.parametrize("legacy", [True, False])
def test_current_and_legacy_cloud_are_preserved(cloud, legacy):
    sensing = {"ndvi": 0.7, "rvi": 0.2, "cloud_cover": cloud}
    if not legacy:
        sensing["index_observations"] = {
            key: {"current": True} for key in ("ndvi", "rvi", "cloud_cover")
        }
    assert _state(sensing=sensing).operational_truths["cloud_cover_pct"] == cloud


@pytest.mark.parametrize("flags", [{}, {"current": True}, {"current": False}])
def test_soil_currency_reaches_salinity_gate(flags):
    state = _state(soil={"ec_dsm": 9.0, **flags})
    current = flags.get("current", True)
    assert ("salinity_risk" in state.operational_truths) is current
    assert ("soil_ec (not current)" in state.missing_signals) is not current
    assert (state.confidence == "none") is not current


@pytest.mark.parametrize(
    ("answer", "heard"),
    [
        ({"cloud_cover": 90.0}, True),
        ({"cloud_cover": 90.0, "evidence": {"ndvi": {"cloud_pct": 5.0}}}, True),
        # Named by no image and by no caller: an answer without evidence cannot say whose it is.
        ({"cloud_pct": 90.0}, False),
    ],
)
def test_the_callers_own_cloud_is_heard(monkeypatch, answer, heard):
    monkeypatch.setattr(adapters, "get_indices_sync", lambda *_, **__: {"ndvi": 0.7} | answer)
    sensing = adapters.sensing_adapter(
        SimpleNamespace(field_id="field", tenant_id="tenant", lat=15.0, lon=44.0)
    )
    signals = normalize_signals(CollectorResult(raw={"sensing": sensing}))
    (cloud,) = [s for s in signals if s.source == "cloud_cover"]
    assert (cloud.value, cloud.current) == (90.0, heard)
