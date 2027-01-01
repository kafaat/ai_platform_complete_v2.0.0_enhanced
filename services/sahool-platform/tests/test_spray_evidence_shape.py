"""Malformed provider decisions cannot authorize a spray window."""

import pytest
from core.weather_signals import spray_signals_from_operation_plan

from shared.spray_window import confirmed_spray_window


@pytest.mark.parametrize("hour", [0, 1])
@pytest.mark.parametrize(
    "bad",
    [
        {"limiting_factors": "rain_present"},
        {"limiting_factors": 42},
        {"limiting_factors": [{"factor": "rain_present"}]},
        {"suitability": ["unsafe"]},
    ],
)
def test_malformed_spray_evidence(hour, bad):
    frames = [
        {
            "hour_offset": i,
            "weather_time": f"2027-01-01T0{i}:00",
            "operation": {"safe": True, "score": 0.91, "limiting_factors": []},
        }
        for i in (0, 1)
    ]
    plan = {"operations": [{"operation": "spraying", "frames": frames}]}
    assert confirmed_spray_window(frames, frames[0])
    assert [s.signal_type for s in spray_signals_from_operation_plan(plan)] == ["spray_window_open"]
    frames[hour]["operation"].update(bad)
    assert not confirmed_spray_window(frames, frames[0])
    signals = spray_signals_from_operation_plan(plan)
    assert [s.signal_type for s in signals] == ["spray_unsafe"]
    assert signals[0].confidence_score == 0
