"""اختبارات نقيّة لمساعِدات تشكيل ردّ موجِّه phenology (لا قاعدة، offline).

تختبر ``_shape_phenology`` و``_shape_stage_actions`` (دالّتان نقيّتان module-level)
مباشرةً بعد القراءة المفترضة من القاعدة — تماماً كما تستدعيهما النقطتان. تغطّي:
المسار السعيد (فاصوليا مبذورة قبل 60 يوماً ⇒ مرحلة 'mid'، خطّ زمن من 4 مراحل بحالات،
Kc طوريّ 1.15)، والمحصول المجهول، وغياب تاريخ البذار (صدق: available=False).
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from api.routers.phenology import (
    _first_season_crop,
    _shape_phenology,
    _shape_stage_actions,
)

pytestmark = pytest.mark.unit

TODAY = date(2026, 6, 16)
SOWN_60D = TODAY - timedelta(days=60)


# ─── _shape_phenology ──────────────────────────────────────────────────────


def test_phenology_common_bean_60d_is_mid_stage():
    out = _shape_phenology("common bean", SOWN_60D, today=TODAY)
    assert out["available"] is True
    assert out["days_after_sowing"] == 60
    assert out["crop_id"] == "common_bean"
    assert out["current_stage"]["stage"] == "mid"


def test_phenology_timeline_has_four_stages_with_statuses():
    out = _shape_phenology("common bean", SOWN_60D, today=TODAY)
    timeline = out["timeline"]
    assert len(timeline) == 4
    statuses = [s["status"] for s in timeline]
    assert statuses == ["past", "past", "current", "upcoming"]
    # كلّ مرحلة بتواريخ مطلقة + اسم عربيّ
    for st in timeline:
        assert "start_date" in st and "end_date" in st
        assert st["name_ar"]


def test_phenology_current_stage_kc_is_115():
    out = _shape_phenology("common bean", SOWN_60D, today=TODAY)
    assert out["current_stage_kc"] == 1.15


def test_phenology_accepts_arabic_crop_name():
    out = _shape_phenology("فاصوليا", SOWN_60D, today=TODAY)
    assert out["available"] is True
    assert out["crop_id"] == "common_bean"
    assert out["current_stage"]["stage"] == "mid"


def test_phenology_unknown_crop_unavailable():
    out = _shape_phenology("zzz-not-a-crop", SOWN_60D, today=TODAY)
    assert out["available"] is False
    assert "reason_ar" in out and out["reason_ar"]
    assert "timeline" not in out


def test_phenology_no_sowing_date_unavailable():
    out = _shape_phenology("common bean", None, today=TODAY)
    assert out["available"] is False
    assert "reason_ar" in out and out["reason_ar"]


def test_phenology_none_crop_unavailable():
    out = _shape_phenology(None, SOWN_60D, today=TODAY)
    assert out["available"] is False


# ─── _shape_stage_actions ──────────────────────────────────────────────────


def test_stage_actions_common_bean_60d_suggests_mid_action():
    out = _shape_stage_actions("common bean", SOWN_60D, today=TODAY)
    assert out["available"] is True
    assert out["current_stage"] == "mid"
    assert len(out["suggestions"]) == 1
    sug = out["suggestions"][0]
    assert sug["stage"] == "mid"
    assert sug["stage_name_ar"]
    assert sug["action_ar"]
    # اقتراحات فقط — منوّه به في الردّ
    assert "note_ar" in out


def test_stage_actions_unknown_crop_unavailable():
    out = _shape_stage_actions("zzz-not-a-crop", SOWN_60D, today=TODAY)
    assert out["available"] is False
    assert "suggestions" not in out


def test_stage_actions_no_sowing_date_unavailable():
    out = _shape_stage_actions("common bean", None, today=TODAY)
    assert out["available"] is False


def test_stage_actions_age_past_cycle_unavailable():
    # عمر بعيد جدّاً يتجاوز آخر مرحلة ⇒ لا مرحلة حاليّة ⇒ available=False
    out = _shape_stage_actions("common bean", TODAY - timedelta(days=5000), today=TODAY)
    assert out["available"] is False


# ─── _first_season_crop ────────────────────────────────────────────────────


def test_first_season_crop_from_json_string():
    assert _first_season_crop('["common bean", "wheat"]', "fallback") == "common bean"


def test_first_season_crop_from_list():
    assert _first_season_crop(["wheat"], "fallback") == "wheat"


def test_first_season_crop_empty_falls_back():
    assert _first_season_crop([], "fallback") == "fallback"
    assert _first_season_crop("not-json", "fallback") == "fallback"
    assert _first_season_crop(None, "fallback") == "fallback"


@pytest.mark.unit
@pytest.mark.parametrize("route", ["field_phenology", "field_stage_actions"])
async def test_a_request_across_midnight_reads_one_day(monkeypatch, route):
    """The stage, the weather and ``as_of`` of one answer belong to the day the request began on."""
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from api import field_season_projection
    from api.routers import phenology as ph

    ticks = iter([datetime(2026, 3, 1, 23, 59, 59, tzinfo=UTC)])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(ticks, datetime(2026, 3, 2, 0, 0, 1, tzinfo=UTC))

    @asynccontextmanager
    async def connection(_user):
        yield None

    async def season(_conn, _field_id):
        return {
            "crop": "maize",
            "season_id": "s",
            "cultivar": None,
            "sowing_date": date(2026, 1, 1),
            "lat": 15.0,
            "lon": 44.0,
        }

    asked, shaped = [], []

    async def weather(**kwargs):
        asked.append((kwargs["as_of"], kwargs["today"]))

    def shape(_crop, _sowing_date, *, today=None, weather=None):
        shaped.append(today)
        return {}

    monkeypatch.setattr(ph, "datetime", Clock)
    monkeypatch.setattr(ph, "tenant_connection", connection)
    monkeypatch.setattr(ph, "_active_season", season)
    monkeypatch.setattr(ph, "_shape_phenology", shape)
    monkeypatch.setattr(ph, "_shape_stage_actions", shape)
    monkeypatch.setattr(field_season_projection, "gather_season_weather_inputs", weather)

    out = await getattr(ph, route)("f", SimpleNamespace(tenant_id="t"))

    began = date(2026, 3, 1)
    assert asked == [(began, began)]
    assert shaped == [began]
    assert out.get("as_of", "2026-03-01") == "2026-03-01"
