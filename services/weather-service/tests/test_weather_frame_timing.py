from datetime import datetime

import pytest

from shared.weather_frame_timing import spray_frame_time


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
