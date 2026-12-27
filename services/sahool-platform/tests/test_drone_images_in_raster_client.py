"""A drone's accepted image measures its own day; no reader of a history gets it among the
satellite's (ADR-0061)."""

import asyncio

import api.raster_service_client as client
import pytest

pytestmark = pytest.mark.unit

DAYS = {"2026-11-01": 0.40, "2026-11-11": 0.50, "2026-11-21": 0.80}
DRONE = "2026-11-21"


@pytest.fixture(autouse=True)
def raster(monkeypatch):
    async def answer(path, *, params, **_):
        assert path == "/v1/fields/f1/timeseries"
        asked = [d for d in params.get("dates", "").split(",") if d] or list(DAYS)
        points = [
            {"datetime": d, "mean": DAYS[d], "quality_gate_passed": True, "scene_id": d}
            | ({"drone_image": True} if d == DRONE else {})
            for d in asked
        ]
        return {"points": points}

    async def dates(*_, **__):
        rows = [{"date": d, "has_cog": True} for d in DAYS]
        return {"field_id": "f1", "dates": rows}

    monkeypatch.setattr(client, "raster_get_json", answer)
    monkeypatch.setattr(client, "get_available_dates", dates)


def _days(points):
    return [p["datetime"] for p in points]


def test_a_history_holds_the_satellites_images_only():
    whole = asyncio.run(client.get_field_timeseries("f1", tenant_id="t1"))
    assert _days(whole) == ["2026-11-01", "2026-11-11"]


def test_the_newest_image_may_be_a_drones_and_a_compared_pair_is_not():
    def newest(count):
        return asyncio.run(
            client.latest_index_points("f1", tenant_id="t1", index="ndvi", count=count)
        )

    assert _days(newest(1)) == [DRONE]
    assert _days(newest(2)) == ["2026-11-11", "2026-11-01"]


def test_the_scene_of_a_day_may_be_a_drones():
    day = asyncio.run(
        client.get_field_timeseries("f1", tenant_id="t1", dates=DRONE, drone_images=True)
    )
    assert _days(day) == [DRONE] and day[0]["drone_image"] is True
