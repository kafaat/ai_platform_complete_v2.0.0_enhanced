"""اختبارات قبول: سياسة دليل القرار لـNDVI (C5).

يثبت أنّ NDVI **لا يقلب قراراً قانونيّاً/تشغيليّاً وحده** دون معايرة:
  • لا قيمة ⇒ informational.
  • قيمة بلا معايرة/سياق ⇒ supporting (الافتراضيّ) — لا حجب.
  • قيمة + سياق محصول كامل + معايرة محليّة + جودة مشهد ⇒ decision_blocking.
  • معايرة لكن غيوم/نضارة سيّئة ⇒ supporting (بوّابة الجودة).
  • **ثابت سلامة:** decision_blocking مستحيل دون locally_calibrated=True.
  • **حارس بنيويّ:** ``resolve_field_state`` لا يقبل قيمة NDVI (عُمر فقط) ⇒ القيمة
    لا تدخل القرار أصلاً.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from api.evidence_policy import (  # noqa: E402
    EVIDENCE_DECISION_BLOCKING,
    EVIDENCE_INFORMATIONAL,
    EVIDENCE_SUPPORTING,
    classify_ndvi_evidence,
)
from api.field_operational_state import resolve_field_state  # noqa: E402

# سياق محصول كامل + معايرة + جودة جيّدة (الحالة الوحيدة المسموح فيها بالحجب).
_FULL = dict(
    crop="wheat",
    growth_stage="mid",
    planting_date="2026-01-01",
    locally_calibrated=True,
    cloud_pct=5.0,
    ndvi_age_days=3.0,
)


def test_no_value_is_informational():
    r = classify_ndvi_evidence(ndvi_mean=None)
    assert r["role"] == EVIDENCE_INFORMATIONAL
    assert r["confidence"] == 0.0


def test_value_without_context_is_supporting():
    """قيمة موجودة بلا معايرة/سياق ⇒ supporting، لا تحجب."""
    r = classify_ndvi_evidence(ndvi_mean=0.3)
    assert r["role"] == EVIDENCE_SUPPORTING
    assert r["calibrated"] is False


def test_full_context_and_calibration_is_decision_blocking():
    r = classify_ndvi_evidence(ndvi_mean=0.2, **_FULL)
    assert r["role"] == EVIDENCE_DECISION_BLOCKING
    assert r["calibrated"] is True


def test_poor_scene_quality_blocks_promotion():
    """معايرة + سياق لكن غيوم فوق العتبة ⇒ يبقى supporting (جودة المشهد)."""
    bad = dict(_FULL)
    bad["cloud_pct"] = 80.0
    r = classify_ndvi_evidence(ndvi_mean=0.2, **bad)
    assert r["role"] == EVIDENCE_SUPPORTING


def test_stale_ndvi_blocks_promotion():
    """معايرة + سياق لكن مشهد بايت ⇒ يبقى supporting."""
    stale = dict(_FULL)
    stale["ndvi_age_days"] = 60.0
    r = classify_ndvi_evidence(ndvi_mean=0.2, **stale)
    assert r["role"] == EVIDENCE_SUPPORTING


@pytest.mark.parametrize("crop", ["wheat", None])
@pytest.mark.parametrize("cloud", [5.0, 90.0])
@pytest.mark.parametrize("stage", ["mid", None])
def test_safety_invariant_no_blocking_without_calibration(crop, cloud, stage):
    """ثابت السلامة: لا decision_blocking أبداً دون معايرة محليّة، مهما اكتمل الباقي."""
    r = classify_ndvi_evidence(
        ndvi_mean=0.2,
        crop=crop,
        growth_stage=stage,
        planting_date="2026-01-01",
        locally_calibrated=False,  # المعايرة مُطفأة
        cloud_pct=cloud,
        ndvi_age_days=3.0,
    )
    assert r["role"] != EVIDENCE_DECISION_BLOCKING


def test_resolve_field_state_has_no_ndvi_value_param():
    """حارس بنيويّ: القرار يأخذ عُمر NDVI فقط لا قيمته ⇒ القيمة لا تقلب الصلاحيّة."""
    params = set(inspect.signature(resolve_field_state).parameters)
    assert "ndvi_age_days" in params, "نضارة NDVI (العُمر) مُدخَل مشروع"
    for forbidden in ("ndvi", "ndvi_mean", "ndvi_value"):
        assert forbidden not in params, (
            f"قيمة NDVI ({forbidden}) دخلت قرار الصلاحيّة — يخالف سياسة C5 (إشارة لا حاكم)"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


@pytest.mark.parametrize("age", [-1, 0, 14, 15, None])
def test_decision_and_projection_use_same_observation_window(age):
    from datetime import date, timedelta

    from api.evidence_policy import current_ndvi

    today = date(2026, 12, 26)
    observed = None if age is None else today - timedelta(days=age)
    expected = age in (0, 14)
    assert (current_ndvi(0.0, observed, today) == 0.0) is expected
    scene = dict(_FULL, ndvi_age_days=age, max_age_days=90)
    result = classify_ndvi_evidence(ndvi_mean=0.0, **scene)
    assert (result["role"] == EVIDENCE_DECISION_BLOCKING) is expected


@pytest.mark.parametrize("mean", [True, -1.01, 1.01, float("nan"), float("inf"), "0.5"])
def test_unusable_mean_is_never_an_observation(mean):
    result = classify_ndvi_evidence(ndvi_mean=mean, **_FULL)
    assert result["role"] == EVIDENCE_INFORMATIONAL
    assert result["ndvi_mean"] is None


@pytest.mark.parametrize("cloud", [None, False, -1, float("nan"), "0"])
def test_unknown_or_invalid_cloud_cannot_promote_evidence(cloud):
    result = classify_ndvi_evidence(ndvi_mean=0.5, **dict(_FULL, cloud_pct=cloud))
    assert result["role"] == EVIDENCE_SUPPORTING


@pytest.mark.parametrize("value", [False, True, 1.01, -1.01, float("nan"), float("inf"), "0.5"])
def test_invalid_mean_cannot_be_used_as_evidence(value):
    result = classify_ndvi_evidence(ndvi_mean=value, **_FULL)
    assert result["role"] == EVIDENCE_INFORMATIONAL
    assert result["ndvi_mean"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"cloud_pct": None},
        {"cloud_pct": -1},
        {"cloud_pct": False},
        {"ndvi_age_days": None},
        {"ndvi_age_days": -1},
        {"ndvi_age_days": True},
        {"locally_calibrated": "false"},
        {"scl_valid": 0},
        {"crop": " "},
        {"crop": True},
        {"planting_date": "2026-02-31"},
    ],
)
def test_incomplete_or_invalid_metadata_cannot_escalate(change):
    assert classify_ndvi_evidence(ndvi_mean=0, **(_FULL | change))["role"] == EVIDENCE_SUPPORTING


@pytest.mark.parametrize("mean", [-1, 0, 1])
def test_valid_measurement_boundaries_are_inclusive(mean):
    metadata = _FULL | {"cloud_pct": 20, "ndvi_age_days": 14}
    assert classify_ndvi_evidence(ndvi_mean=mean, **metadata)["role"] == EVIDENCE_DECISION_BLOCKING


@pytest.mark.parametrize("zone", ["Etc/GMT-14", "Etc/GMT+12"])
def test_ndvi_uses_utc_day_in_every_server_timezone(monkeypatch, zone):
    import time
    from datetime import UTC, datetime, timedelta

    from api.evidence_policy import current_ndvi

    try:
        with monkeypatch.context() as environment:
            environment.setenv("TZ", zone)
            time.tzset()
            today = datetime.now(UTC).date()
            assert current_ndvi(0.4, today) == 0.4
            assert current_ndvi(0.4, today - timedelta(days=14)) == 0.4
            assert current_ndvi(0.4, today - timedelta(days=15)) is None
            assert current_ndvi(0.4, today + timedelta(days=1)) is None
            assert current_ndvi(0.4, today + timedelta(days=1), allow_clock_skew=True) == 0.4
    finally:
        time.tzset()
