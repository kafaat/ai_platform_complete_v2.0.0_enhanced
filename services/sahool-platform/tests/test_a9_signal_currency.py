"""Preserve source eligibility through normalization and field-state composition."""

import pytest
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


@pytest.mark.parametrize("age, expected", [(364, True), (365, False), (-1, False), (None, False)])
def test_lab_ec_uses_its_own_day(age, expected):
    from datetime import UTC, datetime, timedelta

    from core.field_intelligence_adapters import soil_signal_from_profile

    today = datetime.now(UTC).date()
    ec = {
        "value": 9.0,
        "unit": "dS/m",
        "selected_source": "laboratory",
        "verification_required": False,
        "observed_at": (today - timedelta(days=age)).isoformat() if age is not None else None,
    }
    profile = {
        "quality_gate": {"passed": True},
        "effective_at": today.isoformat(),
        "layers": [{"properties": {"ec": ec}}],
    }
    soil = soil_signal_from_profile(profile)
    assert soil["current"] is expected
    assert ("salinity_risk" in _state(soil=soil).operational_truths) is expected


@pytest.mark.parametrize("value", [-1, float("inf"), float("nan"), 10**400, True, 0.0])
def test_lab_ec_rejects_invalid_numbers_without_losing_zero(value):
    from datetime import UTC, datetime

    from core.field_intelligence_adapters import soil_signal_from_profile

    ec = {
        "value": value,
        "unit": "dS/m",
        "selected_source": "laboratory",
        "verification_required": False,
        "observed_at": datetime.now(UTC).isoformat(),
    }
    signal = soil_signal_from_profile(
        {"quality_gate": {"passed": True}, "layers": [{"properties": {"ec": ec}}]}
    )
    if value == 0:
        assert signal["current"] and signal["ec_dsm"] == 0
    else:
        assert signal is None
