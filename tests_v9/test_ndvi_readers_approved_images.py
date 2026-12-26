"""The field card and the regional bulletin show only NDVI that raster-service approved.

Both read ``zonal_stats``, which records neither the scene, the boundary nor the measured share of
the field, and the card set it beside the newest scene of an unrelated query.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
FIELD, TENANT = "field-1", "aaaaaaaa-0000-4000-8000-00000000000a"


def _day(ago: int) -> str:
    return (date.today() - timedelta(days=ago)).isoformat()


def _point(mean, ago, *, revision=2, **over):
    return {
        "datetime": _day(ago),
        "mean": mean,
        "scene_id": f"scene-{ago}",
        "cloud_pct": 3.0,
        "geometry_revision": revision,
        "quality_gate_passed": True,
    } | over


@pytest.fixture
def card(monkeypatch):
    """The card's NDVI signals for what raster answers; its own field boundary is revision 2."""
    from api import platform_runtime, raster_service_client
    from api.routers import field_intelligence
    from core.canonical_schemas import UserRole, UserSchema

    asked: list[dict] = []

    class Conn:
        async def fetchval(self, _sql, field_id):
            assert field_id == FIELD
            return held["revision"]

    held = {"revision": 2, "pool": object()}

    @asynccontextmanager
    async def connection(_user):
        yield Conn()

    def signals(answer, *, revision=2, pool=True):
        async def raster(path, *, tenant_id, params, timeout_s):
            assert (path, tenant_id) == (f"/v1/fields/{FIELD}/timeseries", TENANT)
            asked.append(params)
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, dict):
                return answer
            if answer is None:
                await asyncio.sleep(1)
                return {"field_id": FIELD, "index": "ndvi", "points": [_point(0.6, 2)]}
            sure = {"absence_confirmed": True} if answer == [] else {}
            return {"field_id": FIELD, "index": "ndvi", "points": answer} | sure

        held["revision"] = revision
        monkeypatch.setattr(platform_runtime, "_DB_POOL", object() if pool else None)
        monkeypatch.setattr(platform_runtime, "tenant_connection", connection)
        monkeypatch.setattr(raster_service_client, "raster_get_json", raster)
        user = UserSchema("u", TENANT, UserRole.OWNER, "w")
        return asyncio.run(field_intelligence._card_ndvi_signals(user, FIELD))

    signals.asked = asked
    return signals


def test_figure_history_and_scene_come_from_one_approved_series(card):
    # As raster sends them: oldest first.
    got = card([_point(0.4, 30), _point(0.5, 12), _point(0.6, 2)])
    assert card.asked == [{"index": "ndvi", "validated_ndvi": "true", "latest": 24}]
    assert (got["ndvi_current"], got["ndvi_history"]) == (0.6, [0.6, 0.5, 0.4])
    scene = got["latest_scene"]
    assert (scene["scene_id"], scene["acquisition_date"]) == ("scene-2", _day(2))
    assert (scene["geometry_revision"], scene["cloud_cover"]) == (2, 3.0)
    assert "ndvi_unavailable" not in got


def test_the_card_as_a_whole_carries_them(card, monkeypatch):
    from api.routers import field_intelligence
    from core.canonical_schemas import UserRole, UserSchema

    card([_point(0.6, 2)])
    user = UserSchema("u", TENANT, UserRole.OWNER, "w")
    signals = asyncio.run(field_intelligence._fetch_card_signals(user, FIELD))
    assert signals["ndvi_current"] == 0.6
    assert signals["latest_scene"]["scene_id"] == "scene-2"


def test_a_raster_that_does_not_finish_is_not_waited_for(card, monkeypatch):
    from api import raster_service_client

    asked = raster_service_client.approved_ndvi_points
    assert asked.__kwdefaults__["timeout_s"] <= 20.0
    monkeypatch.setitem(asked.__kwdefaults__, "timeout_s", 0.05)
    assert card(None) == {"ndvi_unavailable": "approved_images_unavailable"}


def test_figures_of_an_older_boundary_are_left_out(card):
    got = card([_point(0.5, 12), _point(0.9, 2, revision=1)])
    assert (got["ndvi_current"], got["ndvi_history"]) == (0.5, [0.5])
    assert got["latest_scene"]["scene_id"] == "scene-12"
    unknown = card([_point(0.9, 2, revision=None)])
    assert unknown == {"ndvi_unavailable": "no_approved_image"}


@pytest.mark.parametrize("ago, current", [(14, 0.6), (15, None), (-1, 0.6), (-2, None)])
def test_only_a_recent_image_speaks_for_today(card, ago, current):
    got = card([_point(0.6, ago)])
    assert got.get("ndvi_current") == current
    reason = None if current else "newest_approved_image_not_current"
    assert got.get("ndvi_unavailable") == reason


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("raster down"),
        {"field_id": "other", "index": "ndvi", "points": []},
        {"field_id": FIELD, "index": "ndmi", "points": []},
        {"field_id": FIELD, "index": "ndvi"},
        # No image approved so far is not yet "no approved image".
        {"field_id": FIELD, "index": "ndvi", "points": []},
        {"field_id": FIELD, "index": "ndvi", "points": [], "absence_confirmed": "true"},
        [_point(5.0, 2)],
        [_point(0.6, 2, quality_gate_passed=False)],
        [{k: v for k, v in _point(0.6, 2).items() if k != "quality_gate_passed"}],
        [_point(None, 2)],
        [_point(float("nan"), 2)],
        [_point(0.6, 2, datetime="soon")],
    ],
)
def test_an_answer_that_is_no_approval_shows_nothing_and_says_so(card, answer):
    assert card(answer) == {"ndvi_unavailable": "approved_images_unavailable"}


def test_no_approved_image_and_no_boundary_are_different_reasons(card):
    assert card([]) == {"ndvi_unavailable": "no_approved_image"}
    asked = len(card.asked)
    nothing = {"ndvi_unavailable": "field_boundary_unavailable"}
    assert card([_point(0.6, 2)], revision=None) == nothing
    assert card([_point(0.6, 2)], pool=False) == nothing
    assert len(card.asked) == asked


def test_no_platform_code_reads_the_unqualified_statistics():
    """``zonal_stats`` cannot show that its rows rest on approved images: no reader comes back."""
    import re

    reads = re.compile(r"\b(?:FROM|JOIN)\s+(?:public\.)?zonal_stats\b", re.IGNORECASE)
    assert reads.search("SELECT mean FROM zonal_stats WHERE")
    found = [
        str(path.relative_to(_PLATFORM))
        for path in sorted(_PLATFORM.rglob("*.py"))
        if "tests" not in path.parts and reads.search(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def _bulletin(rows, floor=5, **fields):
    from core.regional_bulletin import build_regional_bulletin, bulletin_rows_to_records

    records = [r | fields for r in bulletin_rows_to_records(rows)]
    return build_regional_bulletin(records, min_fields_privacy=floor)


def _rows(*values, gov="Ibb"):
    return [{"field_id": f"f{i}", "gov": gov, "ndvi_current": v} for i, v in enumerate(values)]


def test_a_bulletin_that_compares_nothing_claims_no_condition():
    answer = _bulletin(_rows(*[0.6] * 5, 0.3))
    area = answer["governorates"][0]
    assert (area["condition"], area["fields_with_history"]) == ("unknown", 0)
    assert area["confidence"] == 0.0
    assert (area["mean_ndvi_current"], area["fields_with_current_ndvi"]) == (0.55, 6)
    assert "لا تصنيف في هذه النشرة" in answer["note_ar"]
    assert "التصنيف من شذوذ" not in answer["note_ar"]


def test_a_bulletin_that_does_compare_still_says_how():
    rows = [r | {"ndvi_historical_mean": 0.6, "scene_count": 6} for r in _rows(*[0.6] * 6)]
    answer = _bulletin(rows)
    assert answer["governorates"][0]["condition"] == "favourable"
    assert answer["governorates"][0]["confidence"] > 0
    assert "التصنيف من شذوذ" in answer["note_ar"]


def test_the_mean_of_a_few_fields_is_not_published():
    # Six fields, four of them measured: below the floor of five the mean points at the few.
    area = _bulletin(_rows(0.6, 0.6, 0.6, 0.6, None, None))["governorates"][0]
    assert (area["mean_ndvi_current"], area["fields_with_current_ndvi"]) == (None, 4)
    # Nor beside the districts, where a subtraction would give it.
    split = _bulletin(_rows(*[0.6] * 6), district="Jibla")["governorates"][0]
    assert split["districts"][0]["status"] == "published"
    assert "mean_ndvi_current" not in split["districts"][0]
    hidden = _bulletin(_rows(*[0.6] * 6) + _rows(*[0.6] * 3, gov="Taiz"))["governorates"]
    assert [g["status"] for g in hidden] == ["suppressed_for_privacy"] * 2
    assert not any("mean_ndvi_current" in g for g in hidden)


def test_a_higher_floor_asked_for_holds_for_the_mean_too():
    # Ten fields, eight of them measured: enough for the usual floor, not for the one asked for.
    rows = _rows(*[0.6] * 8, None, None)
    assert _bulletin(rows)["governorates"][0]["mean_ndvi_current"] == 0.6
    area = _bulletin(rows, floor=10)["governorates"][0]
    assert (area["status"], area["mean_ndvi_current"]) == ("published", None)
    assert area["fields_with_current_ndvi"] == 8


def test_the_bulletin_route_says_what_its_figures_rest_on(monkeypatch):
    from api import platform_runtime
    from api.routers import regional_bulletin
    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema("u", TENANT, UserRole.OWNER, "w")

    def answer():
        call = regional_bulletin.regional_bulletin(period=None, min_fields_privacy=5, user=user)
        return asyncio.run(call)

    class Conn:
        async def fetch(self, _sql, _farms):
            return _rows(*[0.6] * 6)

    @asynccontextmanager
    async def connection(_user):
        yield Conn()

    async def scoped(_conn, _user):
        return None

    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    basis = answer()["ndvi_basis"]
    assert (basis["current"], basis["history"]) == ("unavailable", "unavailable")
    monkeypatch.setattr(platform_runtime, "_DB_POOL", object())
    monkeypatch.setattr(regional_bulletin, "tenant_connection", connection)
    monkeypatch.setattr(regional_bulletin, "require_server_farm_scope", scoped)
    monkeypatch.setattr(regional_bulletin, "_farm_scope", lambda _user: None)
    shown = answer()
    assert shown["ndvi_basis"]["current"] == "raster_approved_and_recent"
    assert shown["governorates"][0]["mean_ndvi_current"] == 0.6
