"""BLOCKER-02 (تقرير جنائيّ): _signal_age_days كان يُسقِط محرّك الحالة على طابع بلا
منطقة زمنيّة (من mobile/IoT) — طرح naive من aware يرفع TypeError غير مُلتقَط.
BLOCKER-01: مسبح القاعدة صار قابلاً للضبط (DB_POOL_MIN/MAX) لا ثابتاً عند 10.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime

import pytest
from core import agronomic_state_engine as engine
from core.agronomic_state_engine import _signal_age_days

pytestmark = pytest.mark.unit


def test_naive_timestamp_does_not_crash():
    """طابع بلا منطقة (مثل ما يرسله mobile) ⇒ يُحسَب العمر بلا TypeError."""
    age = _signal_age_days("2026-06-18T10:00:00")  # naive
    assert age is not None
    assert age >= 0  # في الماضي ⇒ عمر غير سالب


def test_aware_timestamp_still_works():
    assert _signal_age_days("2026-06-18T10:00:00+00:00") is not None
    assert _signal_age_days("2026-06-18T10:00:00Z") is not None


def test_none_and_garbage_return_none():
    assert _signal_age_days(None) is None
    assert _signal_age_days("not-a-date") is None


def test_pool_env_configurable():
    """BLOCKER-01: نقطة الإقلاع تقرأ DB_POOL_MIN/MAX (لا max_size ثابت عند 10)."""
    base = os.path.join(os.path.dirname(__file__), "..", "api", "main.py")
    src = open(base, encoding="utf-8").read()
    assert "DB_POOL_MIN" in src and "DB_POOL_MAX" in src
    # مسبح التطبيق يستعمل القيمة المضبوطة لا ثابتاً (الجوبز يبقى صغيراً عمداً max_size=4).
    assert "max_size=_pool_max" in src


@pytest.mark.parametrize("hour", [0, 12, 23])
@pytest.mark.parametrize(
    ("taken", "current"),
    [
        (date(2026, 12, 26), True),
        (date(2026, 12, 12), True),  # its fourteenth day, to the last hour of it
        (date(2026, 12, 11), False),
    ],
)
def test_the_last_day_of_an_image_is_one_day_for_every_reader(monkeypatch, hour, taken, current):
    """The stored mean, the kept state and field intelligence judge one image alike."""
    from api.evidence_policy import current_ndvi
    from api.field_state_projection import _to_observed_at_iso

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, hour, 59, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(engine, "datetime", Clock)
    assert (current_ndvi(0.7, taken, date(2026, 12, 26)) is not None) is current
    stamps = (
        taken.isoformat(),  # field intelligence: raster gives the day alone
        _to_observed_at_iso(taken),  # the kept state: the day as its midnight
        f"{taken}T07:34:28Z",
        f"{taken}T10:34:28+03:00",
    )
    for stamp in stamps:
        signal = engine.SignalInput(source="ndvi", value=0.7, observed_at=stamp)
        said = engine.compose_field_state("f", [signal]).contradictions
        stale = [c for c in said if isinstance(c, dict) and c["type"] == "stale_observation"]
        assert bool(stale) is not current, stamp


def test_the_day_of_a_signal_is_its_day_in_utc(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, 12, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(engine, "datetime", Clock)
    assert _signal_age_days("2026-12-12T02:00:00+03:00") == 15  # still the eleventh in UTC
    assert _signal_age_days("2026-12-11T22:00:00-03:00") == 14
    assert _signal_age_days("2027-01-26") == -31  # ahead of the clock is not an old signal
    assert _signal_age_days("0001-01-01T00:00:00+03:00") is None  # no such instant in UTC
