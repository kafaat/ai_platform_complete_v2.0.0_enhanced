"""The platform must distinguish a raster outage from a field without observations."""

import contextlib
from datetime import date
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from api import raster_service_client as raster
from api import yield_heuristics as yields
from fastapi import HTTPException

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-0000000000a4"
START, END = date(2025, 1, 1), date(2025, 3, 10)


def _transport(monkeypatch, response):
    seen = []

    def answer(request):
        seen.append((request.url.path, request.headers["X-Tenant-Id"]))
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(answer))
    )
    return seen


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(503, json={"detail": "raster_lookup_failed"}), "raster_lookup_failed"),
        (
            httpx.Response(503, json={"detail": "raster_image_unreadable"}),
            "raster_image_unreadable",
        ),
        (httpx.Response(503, json={"detail": ["private"]}), "raster_service_unavailable"),
        (httpx.Response(504, text="private"), "raster_service_unavailable"),
        (httpx.Response(429, text="private"), "raster_service_unavailable"),
        (httpx.Response(200, text="private"), "raster_service_unavailable"),
        (httpx.Response(200, json={}), "raster_service_unavailable"),
        (httpx.Response(200, json={"points": {}}), "raster_service_unavailable"),
        (httpx.ReadTimeout("private"), "raster_service_unavailable"),
    ],
)
async def test_decision_refuses_outage_without_revealing_the_cause(monkeypatch, response, code):
    seen = _transport(monkeypatch, response)
    with pytest.raises(HTTPException) as exc:
        await raster.get_field_timeseries("f", tenant_id=TENANT)
    assert (exc.value.status_code, exc.value.detail) == (503, code)
    assert exc.value.headers["Cache-Control"] == "no-store"
    assert exc.value.__context__ is exc.value.__cause__ is None
    # Optional consumers already represent an outage separately as None.
    assert await raster.get_field_timeseries_or_none("f", tenant_id=TENANT) is None
    assert seen == [("/v1/fields/f/timeseries", TENANT)] * 2


@pytest.mark.parametrize("source", ["catalogue", "ndvi"])
async def test_season_scene_preserves_catalogue_and_ndvi_outages(monkeypatch, source):
    async def answer(path, *, params, **kwargs):
        catalogue = path.endswith("/available-dates")
        if ("catalogue" if catalogue else params["index"]) == source:
            raise HTTPException(503, {"detail": "raster_lookup_failed"})
        if catalogue:
            return {"field_id": "f", "dates": [{"date": "2025-03-01", "has_cog": True}]}
        return {"points": []}

    monkeypatch.setattr(raster, "raster_get_json", answer)
    with pytest.raises(HTTPException) as exc:
        await raster.season_state_scene("f", TENANT, START, END)
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_lookup_failed")


@pytest.mark.parametrize(
    ("detail", "reason"),
    [("raster_image_unreadable",) * 2, ("private store text", "raster_service_unavailable")],
)
async def test_an_unread_water_index_leaves_the_scene_standing(monkeypatch, detail, reason):
    async def answer(path, *, params, **kwargs):
        if path.endswith("/available-dates"):
            return {"field_id": "f", "dates": [{"date": "2025-03-01", "has_cog": True}]}
        if params["index"] == "ndmi":
            raise HTTPException(503, {"detail": detail})
        return {"points": [{"datetime": "2025-03-01", "scene_id": "s", "mean": 0.6}]}

    monkeypatch.setattr(raster, "raster_get_json", answer)
    scene = await raster.season_state_scene("f", TENANT, START, END)
    assert (scene["mean"], scene["ndmi"], scene["ndmi_unavailable"]) == (0.6, None, reason)


@pytest.mark.parametrize(
    "catalogue",
    [
        {"field_id": "g", "dates": [{"date": "2025-03-01", "has_cog": True}]},
        {"dates": []},
        {"field_id": "f"},
    ],
    ids=["another field", "no field", "no dates"],
)
async def test_the_catalogue_of_another_field_is_no_season_scene(monkeypatch, catalogue):
    asked = []

    async def answer(path, **kwargs):
        asked.append(path)
        return catalogue

    monkeypatch.setattr(raster, "raster_get_json", answer)
    with pytest.raises(HTTPException) as exc:
        await raster.season_state_scene("f", TENANT, START, END)
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_service_unavailable")
    assert len(asked) == 1


async def test_missing_field_does_not_signal_an_outage(monkeypatch):
    _transport(monkeypatch, httpx.Response(404, json={"detail": "field_not_found"}))
    assert await raster.get_field_timeseries("f", tenant_id=TENANT) == []


async def test_successful_empty_read_remains_an_empty_history(monkeypatch):
    _transport(monkeypatch, httpx.Response(200, json={"available": False, "points": []}))
    assert await raster.get_field_timeseries("f", tenant_id=TENANT) == []
    assert await raster.get_field_timeseries_or_none("f", tenant_id=TENANT) == []


@pytest.mark.parametrize("token", ["not-ascii-é", "trailing ", "header\nline"])
async def test_bad_service_header_rejected_before_io(monkeypatch, token):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", token)
    seen = _transport(monkeypatch, httpx.Response(200, json={"points": []}))
    with pytest.raises(HTTPException) as exc:
        await raster.get_field_timeseries("f", tenant_id=TENANT)
    assert exc.value.status_code == 503 and exc.value.detail == "raster_service_unavailable"
    assert exc.value.__context__ is exc.value.__cause__ is None
    assert not seen


@pytest.mark.parametrize("bad_day", ["2025-03-31", "2025-04-01"])
async def test_yield_asks_for_the_season_before_ranking_images(monkeypatch, bad_day):
    """March's last day governs this season. April can neither rescue nor block it."""
    end = date(2025, 3, 31)
    calls = []

    def answer(request):
        query = dict(request.url.params)
        calls.append(query)
        archive = ["2025-03-30", "2025-03-31", "2025-04-01"]
        days = [d for d in archive if query.get("since", "") <= d < query.get("before", "9999")]
        if days[-1] == bad_day:
            return httpx.Response(503, json={"detail": "raster_image_unreadable"})
        return httpx.Response(
            200,
            json={
                "points": [
                    {"datetime": d, "mean": 0.6, "cloud_pct": 5, "scene_id": d}
                    for d in days
                    if d != bad_day
                ],
                "unreadable_dates": [bad_day] if bad_day in days else [],
            },
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(answer))
    )
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-service-token")

    async def consume():
        window = yields.SeasonWindow("s", "wheat", START, end, "drip")
        result = await yields.collect_server_evidence(
            "f", {}, yields.LoadedSeason(end, window, [], None), TENANT
        )
        return [
            v.removeprefix("raster:ndvi:")
            for v in result.evidence_ids
            if v.startswith("raster:ndvi:")
        ]

    if bad_day == "2025-03-31":
        with pytest.raises(HTTPException) as exc:
            await consume()
        assert (exc.value.status_code, exc.value.detail) == (503, "raster_image_unreadable")
    else:
        assert "2025-03-31" in await consume()
    assert calls == [{"index": "ndvi", "since": "2025-01-01", "before": "2025-04-01"}]


async def _season_images():
    return await raster.get_field_timeseries("f", tenant_id=TENANT, start=START, end=END)


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (
            {
                "points": [
                    {"datetime": "2025-03-09", "mean": 0.6},
                    {"datetime": "2025-03-11", "mean": 0.5},
                ],
                "unreadable_dates": ["2025-03-10"],
            },
            "raster_image_unreadable",
        ),
        ({"points": [], "field_id": "other"}, "raster_service_unavailable"),
        ({"points": [{"mean": 0.6}]}, "raster_service_unavailable"),
        ({"points": None, "available": False}, "raster_service_unavailable"),
        *(
            (
                {"points": [{"datetime": "2025-03-01", "mean": 0.6}], "unreadable_dates": gaps},
                "raster_service_unavailable",
            )
            for gaps in ("2025-02-05", [5], {"2025-02-05": 1}, None)
        ),
    ],
)
async def test_window_rejects_a_malformed_or_out_of_scope_answer(monkeypatch, payload, reason):
    _transport(monkeypatch, httpx.Response(200, json=payload))
    with pytest.raises(HTTPException) as exc:
        await _season_images()
    assert (exc.value.status_code, exc.value.detail) == (503, reason)
    assert exc.value.__context__ is exc.value.__cause__ is None


async def test_an_older_image_that_was_not_read_is_named_and_stops_nothing(monkeypatch):
    """The newest image of the season was read. A day outside the season is not the season's."""
    answer = {
        "points": [{"datetime": day, "mean": 0.6} for day in ("2025-02-01", "2025-03-01")],
        "unreadable_dates": ["2025-02-20", "2025-02-10T07:00:00Z", "2024-12-31", "2025-03-11"],
        "window": {"truncated": True},
    }
    _transport(monkeypatch, httpx.Response(200, json=answer))
    season = await _season_images()
    assert [point["datetime"] for point in season] == ["2025-02-01", "2025-03-01"]
    assert season.unread_days == ("2025-02-10", "2025-02-20") and season.older_left_out
    rows = raster.season_vegetation_rows(season, "f", date(2025, 2, 2), END)
    assert [row["acquisition_date"] for row in rows] == ["2025-03-01"]
    assert rows.warnings_ar() == season.warnings_ar() and len(rows.warnings_ar()) == 2
    whole = await raster.get_field_timeseries("f", tenant_id=TENANT)
    assert len(whole.unread_days) == 4

    window = yields.SeasonWindow("s", "wheat", START, END, "drip")
    loaded = yields.LoadedSeason(END, window, [], None)
    evidence = await yields.collect_server_evidence("f", {}, loaded, TENANT)
    assert "season_images_unread:2" in evidence.warnings
    assert "season_images_older_than_read_limit_left_out" in evidence.warnings

    del answer["unreadable_dates"]
    answer["window"] = {"truncated": False}
    _transport(monkeypatch, httpx.Response(200, json=answer))
    assert (await _season_images()).warnings_ar() == []
    evidence = await yields.collect_server_evidence("f", {}, loaded, TENANT)
    assert not [said for said in evidence.warnings if said.startswith("season_images")]


@pytest.mark.parametrize("newest_unread", ["2025-03-01", "2025-03-05"])
async def test_an_unread_day_as_new_as_the_newest_image_stops_the_season(
    monkeypatch, newest_unread
):
    """An older unread day beside it does not hide it."""
    answer = {
        "points": [{"datetime": day, "mean": 0.6} for day in ("2025-02-01", "2025-03-01")],
        "unreadable_dates": ["2025-02-10", newest_unread],
    }
    _transport(monkeypatch, httpx.Response(200, json=answer))
    with pytest.raises(HTTPException) as exc:
        await _season_images()
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_image_unreadable")


async def test_the_days_of_a_season_are_kept_to_its_last_one():
    points = raster.FieldPoints(
        {"datetime": day, "mean": 0.6} for day in ("2025-03-09", "2025-03-10", "2025-03-11")
    )
    rows = raster.season_vegetation_rows(points, "f", START, END)
    assert [row["acquisition_date"] for row in rows] == ["2025-03-09", "2025-03-10"]


async def test_the_replay_names_the_images_that_are_not_in_its_track(monkeypatch):
    from api.routers import agronomic_replay as replay

    @contextlib.asynccontextmanager
    async def connection(_user):
        yield None

    async def rows(*_):
        return [], "empty"

    async def owned(*_):
        return None

    for name, double in (
        ("tenant_connection", connection),
        ("_rows", rows),
        ("_assert_field_in_tenant", owned),
    ):
        monkeypatch.setattr(replay, name, double)
    monkeypatch.setenv("FEATURE_REPLAY_MAP", "1")
    answer = {"points": [{"datetime": "2025-03-01", "mean": 0.6}]}
    user = SimpleNamespace(tenant_id=TENANT)
    for unread in (["2025-02-20"], []):
        answer["unreadable_dates"] = unread
        _transport(monkeypatch, httpx.Response(200, json=answer))
        said = (await replay.agronomic_replay_endpoint("f", user))["source_status"]["ndvi"]
        assert said["status"] == "available" and said.get("unread_days", []) == unread
        assert ("unread_days" in said) is bool(unread)
    _transport(monkeypatch, httpx.Response(503, json={"detail": "raster_lookup_failed"}))
    said = (await replay.agronomic_replay_endpoint("f", user))["source_status"]["ndvi"]
    assert said["status"] != "available" and "unread_days" not in said


async def test_a_real_empty_season_is_not_a_raster_outage(monkeypatch):
    empty = {
        "field_id": "f",
        "index": "ndvi",
        "available": False,
        "real_data": False,
        "points": [],
        "requested_dates": [],
        "absence_confirmed": False,
        "imagery_outside_window": True,
    }
    _transport(monkeypatch, httpx.Response(200, json=empty))
    assert await _season_images() == []
