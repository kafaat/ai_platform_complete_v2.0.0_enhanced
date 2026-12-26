"""The 3D surface travels beside the field's numbers and never replaces what a person entered."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import api.main  # noqa: F401 — initialises the router dependency cycle
import pytest
from api import raster_service_client
from api.routers import fields

pytestmark = pytest.mark.unit

GEOMETRY = {"type": "Polygon", "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15]]]}
SURFACE = {"rows_m": [[1, 2], [3, None]], "dx_m": 30, "dy_m": 30}
MODEL = {
    "computed": True,
    "field_id": "f1",
    "source": "dem",
    "surface": SURFACE,
    "terrain_source": {"vertical_datum": "EGM2008"},
    "elevation_m": {"min": 1190, "max": 1210, "mean": 1200},
    "slope_deg": {"min": 0, "max": 2, "mean": 1},
    "dominant_aspect": "N",
}
USER = SimpleNamespace(tenant_id="t1", user_id="u1")


@pytest.fixture
def route(monkeypatch):
    state = SimpleNamespace(asked=[], envelope=MODEL, row=None)

    async def fetchrow(*_):
        return {"elevation_m": None, "slope_pct": None, "aspect": None, "geometry": GEOMETRY} | (
            state.row or {}
        )

    @asynccontextmanager
    async def connection(_user):
        yield SimpleNamespace(fetchrow=fetchrow)

    async def raster(field_id, **asked):
        state.asked.append((field_id, asked))
        if isinstance(state.envelope, Exception):
            raise state.envelope
        return state.envelope

    monkeypatch.setattr(fields, "tenant_connection", connection)
    monkeypatch.setattr(fields, "raster_get_field_terrain", raster)
    state.get = lambda **asked: asyncio.run(fields.get_field_terrain("f1", user=USER, **asked))
    return state


def test_without_the_question_nothing_changes(route):
    result = route.get()
    assert "terrain_preview" not in result
    assert route.asked == [("f1", {"tenant_id": "t1", "timeout_s": 20.0})]
    assert result["dem_auto_fill"]["available"] is True


def test_a_field_with_entered_numbers_keeps_them_and_gets_the_surface(route):
    route.row = {"elevation_m": 77.0, "slope_pct": 3.0, "aspect": "S"}
    result = route.get(include_surface=True)
    assert result["elevation"].get("elevation_m") == 77.0
    assert result["terrain_preview"] == {
        "field_id": "f1",
        "surface": SURFACE,
        "source": {"vertical_datum": "EGM2008"},
    }
    assert result["dem_auto_fill"]["available"] is False
    assert result["dem_auto_fill"]["computed"] is None


def test_the_model_is_not_asked_for_entered_numbers_alone(route):
    route.row = {"elevation_m": 77.0}
    route.get()
    assert route.asked == []


def test_numbers_and_surface_come_from_one_read_and_travel_once(route):
    result = route.get(include_surface=True)
    assert len(route.asked) == 1
    assert route.asked[0][1]["include_surface"] is True
    assert result["elevation"].get("elevation_m") == 1200
    assert "surface" not in result["dem_auto_fill"]["computed"]
    assert "surface" in MODEL, "the answer itself is not edited"


@pytest.mark.parametrize(
    "envelope",
    [
        {**MODEL, "field_id": "another"},
        {"computed": False, "source": "dem-not-configured", "surface": SURFACE},
        {key: value for key, value in MODEL.items() if key != "surface"},
        RuntimeError("raster is away"),
    ],
    ids=["another field", "not computed", "no surface", "no answer"],
)
def test_no_surface_is_shown_without_a_measured_one_for_this_field(route, envelope):
    route.envelope = envelope
    assert "terrain_preview" not in route.get(include_surface=True)


@pytest.mark.parametrize("entered", [{}, {"elevation_m": 77.0}], ids=["nothing", "a height"])
def test_a_refusal_keeps_its_reason_whatever_was_entered(route, entered):
    route.row = entered
    route.envelope = {
        "computed": False,
        "source": "field-outside-dem",
        "reason": "outside",
        "user_message": "الحقل خارج النموذج",
    }
    result = route.get(include_surface=True)
    filled = result["dem_auto_fill"]
    assert (filled["source"], filled["reason"]) == ("field-outside-dem", "outside")
    assert filled["computed"]["user_message"] == "الحقل خارج النموذج"
    assert "FIELD_DEM_PATH" not in filled["note_ar"]
    assert result["elevation"].get("elevation_m") == entered.get("elevation_m")


def test_an_answer_for_another_field_fills_no_number(route):
    route.envelope = {**MODEL, "field_id": "another"}
    result = route.get()
    assert result["elevation"].get("elevation_m") is None
    assert result["dem_auto_fill"]["available"] is False


@pytest.mark.parametrize("asked", [True, False])
def test_the_client_sends_the_question_only_when_asked(monkeypatch, asked):
    sent = {}

    async def get_json(path, *, params=None, **_):
        sent.update(params or {})
        return {}

    monkeypatch.setattr(raster_service_client, "raster_get_json", get_json)
    asyncio.run(
        raster_service_client.get_field_terrain("f1", tenant_id="t1", include_surface=asked)
    )
    assert sent == ({"include_surface": "true"} if asked else {})
