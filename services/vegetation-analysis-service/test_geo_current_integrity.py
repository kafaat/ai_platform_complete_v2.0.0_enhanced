"""Current observation must match the request and survive invalid quality evidence."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import vegetation_runtime as runtime

pytestmark = pytest.mark.unit


def _read(monkeypatch, changes, patch, *, series=False):
    point = {
        "datetime": datetime.now(UTC).date().isoformat(),
        "mean": 0.0,
        "scene_id": "S2_test",
        "quality_gate_passed": True,
        **patch,
    }
    payload = {
        "field_id": "f1",
        "index": "ndvi",
        "real_data": True,
        "available": True,
        "points": [point],
        **changes,
    }
    if patch.get("omit_gate"):
        del point["omit_gate"], point["quality_gate_passed"]
    if changes.get("omit_identity"):
        del payload["field_id"], payload["index"]
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    with monkeypatch.context() as scoped:
        scoped.setattr(runtime.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
        if series:
            return asyncio.run(runtime._real_timeseries_from_raster("f1", "ndvi", 45, "t1"))
        return asyncio.run(runtime._current_ndvi_from_raster("f1", tenant_id="t1"))


@pytest.mark.parametrize(
    "changes",
    [
        {"omit_identity": True},
        {"field_id": "other"},
        {"index": "moisture"},
        {"tenant_id": "other"},
        {"real_data": "false"},
        {"available": "false"},
        {"synthetic": True},
    ],
)
def test_current_rejects_mismatched_or_untrusted_payload(monkeypatch, changes):
    assert _read(monkeypatch, changes, {}) == (None, "RASTER_RESPONSE_INVALID")


@pytest.mark.parametrize(
    "patch",
    [
        {"synthetic": True},
        {"real_data": False},
        {"available": False},
        {"field_id": "wrong"},
        {"tenant_id": "other"},
        {"index": "moisture"},
        {"valid_pixel_ratio": 0.0},
        {"valid_pixel_pct": 0.0},
        {"mean": 10**400},
        {"valid_pixel_pct": 10**400},
        {"valid_pixel_ratio": 10**400},
        {"valid_pixel_ratio": 1.1},
        {"valid_pixel_pct": -1},
        {"valid_pixel_ratio": True},
        {"valid_pixel_pct": True},
        {"valid_pixel_pct": 40, "valid_pixel_ratio": 0.8},
        {"scene_id": " "},
    ],
)
def test_current_rejects_invalid_measurement(monkeypatch, patch):
    assert _read(monkeypatch, {}, patch) == (None, "RASTER_RESPONSE_INVALID")


@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        ({}, None),
        ({"valid_pixel_pct": 100}, 100),
        ({"valid_pixel_ratio": 0.755}, 75.5),
        ({"valid_pixel_pct": 75.5, "valid_pixel_ratio": 0.755}, 75.5),
    ],
)
def test_valid_zero_ndvi_is_not_missing(monkeypatch, patch, expected):
    value, code = _read(monkeypatch, {}, patch)
    assert code == "OK"
    assert value["value"] == 0.0
    assert value["valid_pixel_pct"] == expected


@pytest.mark.parametrize("pct", [None, 60.0])
def test_unrounded_ratio_cannot_cross_the_eligibility_threshold(monkeypatch, pct):
    patch = {"valid_pixel_pct": pct, "valid_pixel_ratio": 0.5999999}
    value, code = _read(monkeypatch, {}, patch)
    assert code == "OK"
    assert 59.99 < value["valid_pixel_pct"] < 60


@pytest.mark.parametrize(
    "change",
    [
        {"mean": 17},
        {"mean": True},
        {"mean": "0.5"},
        {"datetime": "2099-01-01"},
        {"datetime": "2025-02-31"},
        {"valid_pixel_ratio": 0},
        {"valid_pixel_pct": 35, "valid_pixel_ratio": 0.75},
        {"quality_score": 10**400},
        {"quality_gate_passed": False},
        {"quality_gate_passed": None},
        {"omit_gate": True},  # an older raster-service, which ignores ``validated_ndvi``
        {"coverage_ratio": 0},
        {"cloud_pct": -1},
        {"degraded": True},
        {"scene_id": " "},
    ],
)
@pytest.mark.parametrize("series", [True, False])
def test_bad_observations_rejected_on_both_paths(monkeypatch, change, series):
    assert _read(monkeypatch, {}, change, series=series) == (None, "RASTER_RESPONSE_INVALID")


def test_window_uses_utc_days_and_drops_obsolete_aggregates(monkeypatch):
    cutoff = datetime.now(UTC).date() - timedelta(days=45)
    early = {"datetime": cutoff.isoformat() + "T01:00:00+03:00"}
    data, code = _read(monkeypatch, {"trend": "up", "monthly_composite": [1]}, early, series=True)
    assert code == "OK" and data["points"] == []
    assert not data.get("trend") and not data.get("monthly_composite")
    assert _read(monkeypatch, {}, early) == (None, "NO_VALIDATED_NDVI_ASSET")
    inside = {"datetime": (cutoff - timedelta(days=1)).isoformat() + "T23:00:00-03:00"}
    data, code = _read(monkeypatch, {}, inside, series=True)
    assert code == "OK" and data["points"][0]["mean"] == 0


def test_bad_second_point_invalidates_entire_trend(monkeypatch):
    valid = {
        "datetime": datetime.now(UTC).date().isoformat(),
        "mean": 0,
        "scene_id": "s",
        "quality_gate_passed": True,
    }
    assert _read(monkeypatch, {"points": [valid]}, {}, series=True)[1] == "OK"
    series = {"points": [valid, {**valid, "mean": 3}], "trend": "up"}
    assert _read(monkeypatch, series, {}, series=True) == (None, "RASTER_RESPONSE_INVALID")


@pytest.mark.parametrize("changes", [{"degraded": True}, {"quality_gate_passed": False}])
def test_rejects_bad_envelope_quality(monkeypatch, changes):
    assert _read(monkeypatch, changes, {}, series=True) == (None, "RASTER_RESPONSE_INVALID")


@pytest.mark.parametrize("newest_first", [True, False])
def test_newest_observation_wins_whatever_the_order(monkeypatch, newest_first):
    now = datetime.now(UTC).date()
    points = [
        {
            "datetime": (now - timedelta(days=age)).isoformat(),
            "mean": mean,
            "scene_id": f"s{age}",
            "quality_gate_passed": True,
        }
        for age, mean in ((1, 0.4), (9, 0.2))
    ]
    points = points if newest_first else points[::-1]
    assert _read(monkeypatch, {"points": points}, {})[0]["value"] == 0.4


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ({"available": False, "reason": "NO_VALIDATED_NDVI_ASSET"}, "NO_VALIDATED_NDVI_ASSET"),
        ({"available": False}, "NO_PROCESSED_IMAGERY"),
        ({"imagery_outside_window": True}, "RASTER_RESPONSE_INVALID"),  # and yet carries a point
    ],
)
def test_the_reason_for_no_observation_is_kept(monkeypatch, answer, code):
    assert _read(monkeypatch, answer, {}) == (None, code)
