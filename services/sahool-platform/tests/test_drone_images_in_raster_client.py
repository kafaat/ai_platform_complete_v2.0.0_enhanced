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


def test_many_new_drone_days_do_not_hide_the_older_pair(monkeypatch):
    flights = {f"2026-12-{day:02}": 0.8 for day in range(1, 10)}
    satellite = {"2026-11-01": 0.40, "2026-11-11": 0.50, "2026-11-21": 0.45}
    asked = []

    async def answer(path, *, params, **_):
        asked.append(params["dates"].split(","))
        return {
            "points": [
                {"datetime": d, "mean": (flights | satellite)[d]}
                | ({"drone_image": True} if d in flights else {})
                for d in asked[-1]
            ]
        }

    async def dates(*_, **__):
        rows = [{"date": d, "has_cog": True} for d in flights | satellite]
        return {"field_id": "f1", "dates": rows}

    monkeypatch.setattr(client, "raster_get_json", answer)
    monkeypatch.setattr(client, "get_available_dates", dates)

    def newest(count):
        asked.clear()
        points = client.latest_index_points("f1", tenant_id="t1", index="ndvi", count=count)
        return _days(asyncio.run(points))

    assert newest(2) == ["2026-11-21", "2026-11-11"]
    assert [len(days) for days in asked] == [4, 4, 4]
    assert newest(1) == ["2026-12-09"] and len(asked) == 1
    flights.clear()
    assert newest(2) == ["2026-11-21", "2026-11-11"] and len(asked) == 1
    satellite.update({f"2026-10-{day:02}": None for day in range(1, 9)})
    satellite.update(dict.fromkeys(["2026-11-01", "2026-11-11", "2026-11-21"]))
    assert newest(2) == [] and len(asked) == 1  # unreadable images are not a reason to go on


def test_the_scene_of_a_day_may_be_a_drones():
    day = asyncio.run(
        client.get_field_timeseries("f1", tenant_id="t1", dates=DRONE, drone_images=True)
    )
    assert _days(day) == [DRONE] and day[0]["drone_image"] is True
