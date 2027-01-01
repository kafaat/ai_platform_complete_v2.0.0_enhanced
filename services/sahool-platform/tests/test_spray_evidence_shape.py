"""Malformed provider decisions cannot authorize a spray window."""

import pytest
from core.weather_signals import spray_signals_from_operation_plan

from shared.spray_window import confirmed_spray_window, spray_blocking_reasons

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("hour", [0, 1])
@pytest.mark.parametrize(
    "bad",
    [
        {"limiting_factors": "rain_present"},
        {"limiting_factors": 42},
        {"limiting_factors": [{"factor": "rain_present"}]},
        {"suitability": ["unsafe"]},
        {"limiting_factors": [""]},
        {"limiting_factors": ["vpd_outside_preferred_range", " rain_present "]},
        {"suitability": "unsafe "},
        {"suitability": ""},
        {"status": ["ok"]},
        {"score": True},
        {"score": False},
        {"score": "0.91"},
        {"score": None},
        {"score": -0.01},
        {"score": 1.01},
        {"score": float("nan")},
        {"score": float("inf")},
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
    assert signals[0].payload["basis"] == "unconfirmed"


@pytest.mark.parametrize("fields", [{}, {"score": 1}, {"score": 0.91, "suitability": "optimal"}])
def test_valid_spray_decision_keeps_nonblocking_cautions(fields):
    decision = {"safe": True, "limiting_factors": ["vpd_outside_preferred_range"], **fields}
    assert spray_blocking_reasons(decision) == []


def test_zero_score_can_describe_a_measured_veto():
    decision = {"safe": False, "score": 0, "limiting_factors": ["rain_present"]}
    assert spray_blocking_reasons(decision) == ["rain_present"]
