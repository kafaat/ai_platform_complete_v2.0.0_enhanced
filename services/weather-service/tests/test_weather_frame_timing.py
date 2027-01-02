from datetime import datetime

import pytest

from shared.spray_window import confirmed_spray_window
from shared.weather_frame_timing import adjacent_spray_hours, spray_frame_time


@pytest.mark.parametrize(
    ("key", "offset", "policy", "stamp", "anchor", "valid"),
    [
        ("+0h", 0, "exact", "12:00", "12:00", True),
        ("+00h", 0, "exact", "12:00", "12:00", True),
        ("+0h", 0, "exact", "12:00", "12:15", True),
        ("now", 0, "current", "12:15", "12:15", True),
        (None, 0, "current", "12:15", "12:15", True),
        ("+03h", 3, "exact", "15:00", "12:15", True),
        ("now", 0, "exact", "12:00", "12:00", False),
        ("+00h", 0, "current", "12:15", "12:15", False),
        ("+0h", 0, "nearest", "12:00", "12:00", False),
        ("+0h", 0, "exact", "12:15", "12:15", False),
        ("+0h", 0, "exact", "13:00", "12:00", False),
        ("+1h", 0, "exact", "12:00", "12:00", False),
        ("+0h", 1, "exact", "13:00", "12:00", False),
        ("bad", 0, "current", "12:15", "12:15", False),
    ],
)
def test_spray_frame_resolution_policy_matches_requested_key(
    key, offset, policy, stamp, anchor, valid
):
    stamp = f"2026-07-08T{stamp}"
    frame = {
        "hour_offset": offset,
        "weather_time": stamp,
        "sample": {
            "time": stamp,
            "time_resolution": {
                "policy": policy,
                "requested_offset_hours": offset,
                "target": stamp,
                "resolved": stamp,
                "anchor": f"2026-07-08T{anchor}",
                "delta_hours": 0,
            },
        },
    }
    if key is not None:
        frame["time"] = key
    assert spray_frame_time(frame) == (datetime.fromisoformat(stamp) if valid else None)


@pytest.mark.parametrize(
    ("key", "policy", "time", "valid"),
    [
        ("now", "current", "12:15", True),
        ("+00h", "exact", "12:00", True),
        ("+0h", "exact", "12:15", False),
        ("+00h", "exact", "12:00:01", False),
        ("+0h", "exact", "12:00:00.000001", False),
        ("+00h", None, "12:15", False),
    ],
)
def test_cached_zero_hour_boundary_without_anchor(key, policy, time, valid):
    stamp = f"2026-07-08T{time}"
    sample = {"time": stamp}
    if policy is not None:
        sample["time_resolution"] = {
            "policy": policy,
            "requested_offset_hours": 0,
            "target": stamp,
            "resolved": stamp,
            "delta_hours": 0,
        }
    frame = {"time": key, "hour_offset": 0, "sample": sample}
    next_hour = {"time": "+1h", "hour_offset": 1, "weather_time": "2026-07-08T13:00"}
    assert spray_frame_time(frame) == (datetime.fromisoformat(stamp) if valid else None)
    assert adjacent_spray_hours(frame, next_hour) is valid


@pytest.mark.parametrize(
    ("key", "stamp", "resolution", "valid"),
    [
        ("+1h", "13:00", True, True),
        ("+01h", "13:00", False, True),
        ("+1h", "13:15", True, False),
        ("+01h", "13:00:01", True, False),
        ("+1h", "13:00:00.000001", True, False),
        ("+1h", "13:15", False, False),
        (None, "13:15", False, False),
    ],
)
def test_cached_future_spray_window_requires_hour_boundary(key, stamp, resolution, valid):
    stamp = f"2026-07-08T{stamp}"
    sample = {"time": stamp}
    if resolution:
        sample["time_resolution"] = {
            "policy": "exact",
            "requested_offset_hours": 1,
            "target": stamp,
            "resolved": stamp,
            "delta_hours": 0,
        }
    frame = {"hour_offset": 1, "sample": sample, "operation": {"safe": True}}
    if key is not None:
        frame["time"] = key
    following = {
        "time": "+2h",
        "hour_offset": 2,
        "weather_time": "2026-07-08T14:00",
        "operation": {"safe": True},
    }
    assert confirmed_spray_window([frame, following], frame) is valid


@pytest.mark.parametrize("cache_state", ["unknown", "STALE", "error"])
def test_unknown_cache_state_vetoes_window(cache_state):
    from shared.spray_window import confirmed_spray_window

    start = {
        "time": "+0h",
        "hour_offset": 0,
        "weather_time": "2026-07-08T12:00",
        "cache_state": cache_state,
        "operation": {"safe": True},
    }
    end = {
        "time": "+1h",
        "hour_offset": 1,
        "weather_time": "2026-07-08T13:00",
        "operation": {"safe": True},
    }
    assert not confirmed_spray_window([start, end], start)


@pytest.mark.parametrize("factor", ["WIND_SPEED_HIGH", "Rain_Present"])
def test_recased_producer_veto_is_rejected(factor):
    from shared.spray_window import spray_blocking_reasons

    assert spray_blocking_reasons({"safe": True, "limiting_factors": [factor]})
