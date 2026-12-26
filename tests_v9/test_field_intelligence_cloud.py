"""Unit tests: live wiring of cloud_cover → fuse_health (field-intelligence).

يحرس إصلاح ثغرتي wiring مؤكَّدتين بقراءة الكود:
  • Gap 1: sensing_adapter كان ينادي /indices غير موجودة (تُضاف النقطة).
  • Gap 2: cloud_cover لم يكن يصل أبداً (cloud=0 دائماً) ⇒ تحويل الوزن للرادار
    في fuse_health لا يُفعَّل. الآن normalize_signals يولّد إشارة cloud_cover،
    sensing_adapter يمرّرها، وتظهر في الحالة الموحّدة (crop_vigor_notes).
"""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")


def _load(modname: str, relpath: str):
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    spec = importlib.util.spec_from_file_location(modname, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    spec.loader.exec_module(mod)
    return mod


def _coordinator():
    return _load("fic", "services/sahool-platform/core/field_intelligence_coordinator.py")


@pytest.mark.unit
def test_normalize_emits_cloud_signal_only_when_present():
    fic = _coordinator()
    # مع غطاء سحب
    res = fic.CollectorResult(raw={"sensing": {"ndvi": 0.6, "cloud_cover": 60.0}})
    sigs = fic.normalize_signals(res)
    cloud = [s for s in sigs if s.source == "cloud_cover"]
    assert len(cloud) == 1 and cloud[0].value == 60.0
    # بلا غطاء سحب ⇒ لا إشارة (لا اختراع)
    res2 = fic.CollectorResult(raw={"sensing": {"ndvi": 0.6}})
    assert not [s for s in fic.normalize_signals(res2) if s.source == "cloud_cover"]


@pytest.mark.unit
def test_cloud_reaches_fuse_health_via_compose_state():
    """end-to-end: إشارة cloud_cover عالية ⇒ ملاحظة تحويل الوزن للرادار في الحالة."""
    fic = _coordinator()
    ase = _load("ase", "services/sahool-platform/core/agronomic_state_engine.py")
    # بلا observed_at ⇒ يبقى None (لا تملؤه ساعة التطبيع) فلا تختلط naive/aware
    collected = fic.CollectorResult(
        raw={"sensing": {"ndvi": 0.6, "ndre": 0.4, "cloud_cover": 60.0}}
    )
    signals = fic.normalize_signals(collected)
    state = ase.compose_field_state("field-x", signals)
    truths = state.operational_truths
    assert truths.get("cloud_cover_pct") == 60.0, "cloud لم يصل لـfuse_health (cloud=0 ثابت)"
    notes = " ".join(truths.get("crop_vigor_notes", []))
    assert "SAR" in notes or "رادار" in notes, f"تحويل الوزن للرادار لم يُفعَّل: {notes!r}"


@pytest.mark.unit
def test_sar_rvi_dominates_under_cloud():
    """مقاومة السحاب الكاملة: صحوٌ ⇒ optical مهيمن؛ سحابٌ ⇒ SAR(rvi) مهيمن."""
    fic = _coordinator()
    ase = _load("ase", "services/sahool-platform/core/agronomic_state_engine.py")
    clear = fic.CollectorResult(raw={"sensing": {"ndvi": 0.6, "ndre": 0.4, "rvi": 0.55}})
    s_clear = ase.compose_field_state("f", fic.normalize_signals(clear))
    assert s_clear.operational_truths.get("crop_vigor_dominant") == "optical"
    cloudy = fic.CollectorResult(
        raw={"sensing": {"ndvi": 0.6, "ndre": 0.4, "rvi": 0.55, "cloud_cover": 60.0}}
    )
    s_cloudy = ase.compose_field_state("f", fic.normalize_signals(cloudy))
    assert s_cloudy.operational_truths.get("crop_vigor_dominant") == "sar"


@pytest.mark.unit
def test_sensing_adapter_passes_cloud_cover(monkeypatch):
    adapters = _load("fia", "services/sahool-platform/core/field_intelligence_adapters.py")
    # P2 raster facade: sensing_adapter reads /indices via get_indices_sync (raster service
    # client) instead of the old local _get_json. Mock the facade; the cloud_cover
    # passthrough behaviour in sensing_adapter is unchanged.
    monkeypatch.setattr(
        adapters,
        "get_indices_sync",
        lambda field_id, *, tenant_id, lat, lon, timeout_s=None: {
            "ndvi": 0.55,
            "cloud_cover": 42.0,
        },
    )

    class _Req:
        field_id, lat, lon, tenant_id = "f1", 15.3, 44.2, "t1"

    out = adapters.sensing_adapter(_Req())
    assert out is not None and out["cloud_cover"] == 42.0 and out["ndvi"] == 0.55


@pytest.mark.unit
def test_indices_endpoint_wired_and_guarded():
    from raster_route_source import raster_combined_source

    main = raster_combined_source(ROOT)  # main.py + routers/ (بعد التفكيك)
    _dec = (
        '@router.get("/v1/indices")'
        if '@router.get("/v1/indices")' in main
        else '@app.get("/v1/indices")'
    )
    assert _dec in main, "نقطة /v1/indices مفقودة (Gap 1)"
    # محميّة بتوكن الخدمة + صدق (real_data / note)
    seg = main[main.index(_dec) :]
    assert "require_service_token" in seg[:1200], "/indices غير محميّة بتوكن الخدمة"
    assert "real_data" in seg[:1200], "/indices لا يُعلن صدق البيانات"


@pytest.mark.unit
def test_sensing_adapter_uses_measured_cloud_and_polygon_coverage(monkeypatch):
    """Register case 1: /indices measured cloud reached nobody (cloud defaulted to 0)."""
    adapters = _load("fia2", "services/sahool-platform/core/field_intelligence_adapters.py")
    monkeypatch.setattr(
        adapters,
        "get_indices_sync",
        lambda field_id, *, tenant_id, lat, lon, timeout_s=None: {
            "ndvi": None,
            "ndmi": 0.2,
            "cloud_cover": None,
            "cloud_pct": 95.0,
            "field_coverage": 0.4,  # bounding-box grid cells, not a field coverage
            "field_valid_pixel_ratio": 0.9,
            "evidence_sufficient": False,
            "evidence_insufficient_reasons": ["quality_score_below_minimum"],
        },
    )

    class _Req:
        field_id, lat, lon, tenant_id = "f1", 15.3, 44.2, "t1"

    out = adapters.sensing_adapter(_Req())
    assert out["cloud_cover"] == 95.0
    assert out["field_coverage"] == 0.9
    assert "ndvi" not in out
    assert out["evidence_insufficient_reasons"] == ["quality_score_below_minimum"]


@pytest.mark.unit
def test_live_radar_keeps_its_own_time_and_polygon_share(monkeypatch):
    from types import SimpleNamespace

    fic = _coordinator()
    adapters = _load("fia_radar", "services/sahool-platform/core/field_intelligence_adapters.py")
    req = SimpleNamespace(field_id="f", lat=15, lon=44, tenant_id="t")
    optical = "2026-12-01T10:00:00Z"
    radar = "2026-02-01T08:30:00Z"
    data = {
        "field_id": "f",
        "real_data": True,
        "ndvi": 0.30,
        "rvi": 0.40,
        "observed_at": optical,
        "field_valid_pixel_ratio": 0.60,
        "evidence": {
            "ndvi": {"sufficient": True, "field_valid_pixel_ratio": 0.98, "observed_at": optical},
            "rvi": {
                "sufficient": True,
                "field_valid_pixel_ratio": 0.60,
                "observed_at": radar[:10],
                "captured_at": radar,
            },
        },
    }
    monkeypatch.setattr(adapters, "get_indices_sync", lambda *a, **k: data)

    def signals():
        sensing = adapters.sensing_adapter(req)
        collected = fic.CollectorResult(raw={"sensing": sensing})
        return {s.source: s for s in fic.normalize_signals(collected)}

    result = signals()
    assert result["ndvi"].observed_at == optical
    assert result["ndvi"].field_coverage == 0.98
    assert result["rvi"].observed_at == radar
    assert result["rvi"].field_coverage == 0.60
    evidence = data["evidence"]["rvi"]
    del evidence["captured_at"]
    assert signals()["rvi"].observed_at == radar[:10]
    evidence["sufficient"] = False
    assert set(signals()) == {"ndvi"}
    evidence["sufficient"] = True
    for invalid in [None, False, 0.59, float("nan"), 1.1]:
        evidence["field_valid_pixel_ratio"] = invalid
        assert set(signals()) == {"ndvi"}
    del data["evidence"]["rvi"]
    assert set(signals()) == {"ndvi"}
    del data["evidence"]
    assert set(signals()) == {"ndvi"}


@pytest.mark.unit
@pytest.mark.parametrize("age", [-1, 0, 14, 15, 40, None])
def test_only_current_optical_images_supply_fusion_cloud(age):
    from datetime import UTC, datetime, timedelta

    fic = _coordinator()
    today = datetime.now(UTC).date()
    current_day = today.isoformat()
    second = None if age is None else (today - timedelta(days=age)).isoformat()

    def observation(stamp, cloud):
        return dict(
            observed_at=stamp, cloud_pct=cloud, sufficient=True, field_valid_pixel_ratio=0.9
        )

    sensing = {
        "ndvi": 0.8,
        "ndre": 0.8,
        "rvi": 0.1,
        "observed_at": current_day,
        "cloud_cover": 95.0,
        "index_evidence": {
            "ndvi": observation(current_day, 0.0),
            "ndre": observation(second, 80.0),
            "rvi": observation(current_day, 95.0),
        },
    }
    signals = fic.normalize_signals(fic.CollectorResult(raw={"sensing": sensing}))
    by_name = {s.source: s for s in signals}
    valid = age in (0, 14)
    assert by_name["ndre"].current is valid
    assert by_name["cloud_cover"].observed_at == (second if valid else current_day)
    truths = fic.compose_field_state("f", signals).operational_truths
    assert truths["cloud_cover_pct"] == (80.0 if valid else 0.0)
    if not valid:
        assert truths["crop_vigor"] == pytest.approx(0.45)


@pytest.mark.unit
def test_unknown_cloud_and_future_or_invalid_capture_do_not_borrow_aggregate():
    from datetime import UTC, datetime, timedelta

    fic = _coordinator()
    today = datetime.now(UTC)
    for stamp in (
        "bad",
        (today + timedelta(hours=1)).isoformat(),
        today.replace(tzinfo=None).isoformat(),
    ):
        sensing = {
            "ndvi": 0.4,
            "rvi": 0.2,
            "cloud_cover": 90.0,
            "observed_at": today.isoformat(),
            "index_evidence": {
                "ndvi": {"observed_at": today.date().isoformat(), "captured_at": stamp},
                "rvi": {"observed_at": today.date().isoformat()},
            },
        }
        signals = fic.normalize_signals(fic.CollectorResult(raw={"sensing": sensing}))
        assert {s.source: s.current for s in signals} == {"ndvi": False, "rvi": True}


def _day(ago):
    return (datetime.now(UTC).date() - timedelta(days=ago)).isoformat()


def _seen(ago, coverage=0.9):
    return {"observed_at": _day(ago), "field_valid_pixel_ratio": coverage, "sufficient": True}


def _live_signals(monkeypatch, **answer):
    """raster's answer through the live adapter, as the coordinator sees it."""
    adapters = _load("fia3", "services/sahool-platform/core/field_intelligence_adapters.py")
    monkeypatch.setattr(adapters, "get_indices_sync", lambda *a, **k: answer)
    fic = _coordinator()
    raw = adapters.sensing_adapter(fic.FieldRequest("f1", lat=1, lon=1, tenant_id="t1"))
    signals = fic.normalize_signals(fic.CollectorResult(raw={"sensing": raw}))
    return {s.source: s for s in signals}, fic.compose_field_state("f1", signals)


@pytest.mark.unit
def test_each_index_carries_the_day_and_coverage_of_its_own_image(monkeypatch):
    instant = _day(1) + "T08:10:00+00:00"
    signals, state = _live_signals(
        monkeypatch,
        ndvi=0.5,
        ndre=0.4,
        rvi=0.7,
        observed_at=_day(1),
        field_valid_pixel_ratio=0.65,
        evidence={
            "ndvi": _seen(1, 0.95) | {"acquisition_datetime": instant},
            "ndre": _seen(8, 0.8),
            "rvi": _seen(3, 0.65),
        },
    )
    assert {k: (s.observed_at, s.field_coverage, s.current) for k, s in signals.items()} == {
        "ndvi": (instant, 0.95, True),
        "ndre": (_day(8), 0.8, True),
        "rvi": (_day(3), 0.65, True),
    }
    assert dict(state.signal_observations) == {"ndvi": instant}  # a day alone is no instant


@pytest.mark.unit
@pytest.mark.parametrize(
    "own",
    [
        _seen(15),
        _seen(-3),
        _seen(1) | {"observed_at": None},
        _seen(1) | {"observed_at": "latest"},
        None,
    ],
    ids=["old", "ahead", "undated", "not a day", "no evidence"],
)
def test_an_index_that_is_not_of_today_feeds_no_truth_under_anothers_date(monkeypatch, own):
    signals, state = _live_signals(
        monkeypatch,
        ndvi=0.92,
        rvi=0.42,
        observed_at=_day(0),
        field_valid_pixel_ratio=0.9,
        evidence={"rvi": _seen(1)} | ({"ndvi": own} if own else {}),
    )
    assert (signals["ndvi"].current, signals["rvi"].current) == (False, True)
    assert state.operational_truths["crop_vigor_dominant"] == "sar"
    assert "lai" not in state.operational_truths
    assert "ndvi (not current)" in state.missing_signals
    assert all(p.get("source") != "ndvi" for p in state.provenance)


@pytest.mark.unit
@pytest.mark.parametrize(
    "value,own",
    [
        (0.92, {"sufficient": False}),
        (0.92, {"sufficient": "true"}),
        (0.92, {"sufficient": None}),
        (0.92, {"field_valid_pixel_ratio": None}),
        (0.92, {"field_valid_pixel_ratio": "0.9"}),
        (0.92, {"field_valid_pixel_ratio": 1.4}),
        (0.92, {"acquisition_datetime": "2999-01-01T00:00:00+00:00"}),
        (1.4, {}),
        (-1.4, {}),
        (float("nan"), {}),
        ("0.92", {}),
        (True, {}),
        (0.92, {"acquisition_datetime": _day(400) + "T08:10:00+00:00"}),
        (0.92, {"observed_at": _day(40), "acquisition_datetime": _day(1) + "T08:10:00+00:00"}),
        (0.92, {"observed_at": "0001-01-01T00:00:00+05:00"}),
        (0.92, {"observed_at": _day(5), "acquisition_datetime": _day(3) + "T08:10:00+00:00"}),
        (0.92, {"observed_at": _day(1), "acquisition_datetime": _day(13) + "T08:10:00+00:00"}),
        (10**400, {}),
        (0.92, {"field_valid_pixel_ratio": 10**400}),
        (0.92, {"cloud_pct": 10**400, "sufficient": False}),
    ],
    ids=lambda case: str(case)[:60],
)
def test_what_raster_did_not_approve_or_cannot_be_feeds_no_truth(monkeypatch, value, own):
    signals, state = _live_signals(
        monkeypatch, ndvi=value, rvi=0.42, evidence={"ndvi": _seen(1) | own, "rvi": _seen(1)}
    )
    assert "ndvi" not in signals or signals["ndvi"].current is False
    assert state.operational_truths["crop_vigor"] == 0.42


@pytest.mark.unit
@pytest.mark.parametrize("own", ["no image", ["image"], 7], ids=str)
def test_an_odd_entry_for_one_index_leaves_the_others_in_place(monkeypatch, own):
    signals, _ = _live_signals(
        monkeypatch, ndvi=0.9, rvi=0.42, evidence={"ndvi": own, "rvi": _seen(1)}
    )
    assert (signals["ndvi"].current, signals["rvi"].current) == (False, True)


@pytest.mark.unit
@pytest.mark.parametrize("evidence", ["no images", ["ndvi"], 7], ids=["text", "list", "number"])
def test_an_odd_list_of_images_approves_none(monkeypatch, evidence):
    signals, state = _live_signals(monkeypatch, ndvi=0.9, observed_at=_day(1), evidence=evidence)
    assert signals["ndvi"].current is False and "crop_vigor" not in state.operational_truths


@pytest.mark.unit
@pytest.mark.parametrize("index", ["ndvi", "ndre", "ndsi", "ndwi", "bsi"])
@pytest.mark.parametrize(
    "value,used", [(-0.5, True), (-1.0, True), (1.0, True), (-1.01, False), (1.01, False)]
)
def test_a_normalised_difference_lies_between_minus_one_and_one(monkeypatch, index, value, used):
    signals, _ = _live_signals(monkeypatch, evidence={index: _seen(1)}, **{index: value})
    assert signals[index].current is used


@pytest.mark.unit
@pytest.mark.parametrize("value,used", [(3.2, True), (-0.4, True), (float("inf"), False)])
def test_the_spectral_salinity_index_has_no_upper_end_but_is_a_number(monkeypatch, value, used):
    signals, _ = _live_signals(monkeypatch, si=value, evidence={"si": _seen(1)})
    assert signals["si"].current is used


@pytest.mark.unit
@pytest.mark.parametrize("instant", ["morning", 8, "0001-01-01T00:00:00+05:00"], ids=str)
def test_an_unreadable_instant_leaves_the_day(monkeypatch, instant):
    own = _seen(1) | {"acquisition_datetime": instant}
    signals, state = _live_signals(monkeypatch, ndvi=0.5, evidence={"ndvi": own})
    assert (signals["ndvi"].current, signals["ndvi"].observed_at) == (True, _day(1))
    assert state.operational_truths["crop_vigor"] == 0.5


@pytest.mark.unit
def test_a_day_and_an_instant_a_time_zone_apart_are_of_one_image(monkeypatch):
    own = _seen(3) | {"acquisition_datetime": _day(2) + "T01:10:00+00:00"}
    signals, _ = _live_signals(monkeypatch, ndvi=0.5, evidence={"ndvi": own})
    assert signals["ndvi"].current is True


@pytest.mark.unit
def test_an_unreadable_day_keeps_no_instant(monkeypatch):
    own = _seen(1) | {"observed_at": "latest", "acquisition_datetime": _day(1) + "T08:10:00Z"}
    signals, state = _live_signals(monkeypatch, ndvi=0.5, evidence={"ndvi": own})
    assert (signals["ndvi"].observed_at, dict(state.signal_observations)) == (None, {})


@pytest.mark.unit
@pytest.mark.parametrize("value,used", [(0.0, True), (1.0, True), (-0.01, False), (1.01, False)])
def test_radar_vegetation_lies_between_zero_and_one(monkeypatch, value, used):
    signals, _ = _live_signals(monkeypatch, rvi=value, evidence={"rvi": _seen(1)})
    assert signals["rvi"].current is used


@pytest.mark.unit
def test_a_share_below_the_limit_is_refused_by_its_own_name(monkeypatch):
    """The state names the share; the adapter doesn't hide it behind "not current"."""
    signals, state = _live_signals(monkeypatch, ndvi=0.9, evidence={"ndvi": _seen(1, 0.55)})
    assert signals["ndvi"].current
    assert "crop_vigor" not in state.operational_truths
    assert any("0.55" in m for m in state.missing_signals)


@pytest.mark.unit
@pytest.mark.parametrize(
    "stamp,ago,used",
    [("T08:10:00Z", 14, True), ("T08:10:00+03:00", 1, True), ("T23:30:00-05:00", 15, True),
     ("T08:10:00", 1, True), ("T08:10:00Z", 15, False)],
)  # fmt: skip
def test_a_full_timestamp_names_its_utc_day(monkeypatch, stamp, ago, used):
    own = _seen(1) | {"observed_at": _day(ago) + stamp}
    signals, _ = _live_signals(monkeypatch, ndvi=0.5, evidence={"ndvi": own})
    assert signals["ndvi"].current is used


@pytest.mark.unit
def test_an_hour_that_has_not_come_is_refused_and_a_day_alone_has_no_hour(monkeypatch):
    soon = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    for own, used in (
        ({"observed_at": soon}, False),
        ({"acquisition_datetime": soon}, False),
        ({"observed_at": _day(-1)}, False),  # #2120 rejects tomorrow,
    ):
        signals, _ = _live_signals(monkeypatch, ndvi=0.5, evidence={"ndvi": _seen(1) | own})
        assert signals["ndvi"].current is used, own


@pytest.mark.unit
def test_an_index_of_fourteen_days_is_still_of_today(monkeypatch):
    signals, state = _live_signals(monkeypatch, ndvi=0.5, evidence={"ndvi": _seen(14)})
    assert signals["ndvi"].current and state.operational_truths["crop_vigor"] == 0.5


@pytest.mark.unit
@pytest.mark.parametrize("index", ["ndvi", "ndre", "ndsi", "ndwi", "bsi", "si", "rvi"])
@pytest.mark.parametrize("own", [_seen(6, 0.7), _seen(15, 0.7), None], ids=["own", "old", "none"])
def test_no_index_takes_the_day_of_another(monkeypatch, index, own):
    other = "ndre" if index == "ndvi" else "ndvi"
    evidence = {other: _seen(1)} | ({index: own} if own else {})
    signals, _ = _live_signals(
        monkeypatch, observed_at=_day(1), evidence=evidence, **{index: 0.4, other: 0.5}
    )
    assert signals[other].current
    if index == "rvi" and own is None:
        assert index not in signals  # #2115 never emits undated radar
        return
    seen = signals[index]
    day, coverage = (own["observed_at"], 0.7) if own else (None, None)
    assert (seen.observed_at, seen.field_coverage) == (day, coverage)
    assert seen.current is (day == _day(6))


def _cloudy(ago, cloud):
    return _seen(ago) | {"cloud_pct": cloud}


@pytest.mark.unit
@pytest.mark.parametrize("ndvi", [0.6, None], ids=["shown", "withheld"])
def test_the_cloud_of_an_image_that_is_not_used_does_not_move_todays_weight(monkeypatch, ndvi):
    clear, radar = _cloudy(2, 4.0), _seen(1)
    signals, state = _live_signals(
        monkeypatch,
        ndvi=ndvi,
        ndre=0.7,
        rvi=0.2,
        cloud_pct=95.0,
        observed_at=_day(1),
        evidence={"ndvi": _cloudy(40, 95.0), "ndre": clear, "rvi": radar},
    )
    cloud, truths = signals["cloud_cover"], state.operational_truths
    assert (cloud.value, cloud.observed_at, cloud.field_coverage) == (4.0, _day(2), 0.9)
    assert (truths["cloud_cover_pct"], truths["crop_vigor_dominant"]) == (4.0, "optical")


@pytest.mark.unit
@pytest.mark.parametrize(
    "evidence,expected",
    [
        ({"ndvi": _cloudy(2, 60.0), "ndre": _cloudy(3, 4.0)}, 60.0),  # both used: the cloudier
        ({"ndre": _cloudy(3, 4.0), "ndmi": _cloudy(1, 95.0)}, 4.0),  # ndmi withheld, not used
        ({"ndmi": _cloudy(1, 95.0), "rvi": _cloudy(1, 99.0)}, 95.0),  # nothing optical is used
        ({"ndmi": _cloudy(40, 95.0)}, None),  # weeks old: today's cloud is unknown
        ({"ndre": _seen(3)}, None),
        ({"ndre": _seen(3), "ndmi": _cloudy(1, 95.0)}, None),  # used, but its cloud is unknown
        ({"ndre": _cloudy(3, 4.0), "bsi": _cloudy(1, 60.0)}, 4.0),  # bsi is never fused
        ({"ndre": _cloudy(3, 0.0), "ndmi": _cloudy(1, 95.0)}, 0.0),  # a clear sky is a measurement
        ({"ndre": _cloudy(3, 4.0), "ndmi": None, "evi": "no image"}, 4.0),
        ({"ndmi": None, "evi": "no image"}, None),
        ({"ndre": _cloudy(3, "60")}, None),
        ({"ndre": _cloudy(3, 140.0)}, None),
        ({"ndre": _cloudy(3, True)}, None),
        ({"ndsi": _cloudy(3, 4.0), "bsi": _cloudy(1, 60.0)}, 4.0),
        ({"ndwi": _cloudy(3, 4.0), "bsi": _cloudy(1, 60.0)}, 4.0),
        ({"ndre": _cloudy(3, float("nan"))}, None),
    ],
    ids=[
        "two used",
        "one withheld",
        "withheld only",
        "old only",
        "not measured",
        "used but unmeasured",
        "never fused",
        "clear",
        "odd entries beside it",
        "odd entries only",
        "text",
        "above 100",
        "a yes",
        "ndsi is fused",
        "ndwi is fused",
        "nan",
    ],
)
def test_the_cloud_is_that_of_the_images_used(monkeypatch, evidence, expected):
    values = {k: 0.5 for k in evidence if k not in ("ndmi", "evi")}
    signals, _ = _live_signals(monkeypatch, cloud_pct=99.0, evidence=evidence, **values)
    assert (signals["cloud_cover"].value if "cloud_cover" in signals else None) == expected


@pytest.mark.unit
@pytest.mark.parametrize("images", [{}, {"ndvi": None}], ids=["not named", "empty"])
def test_a_source_that_names_its_images_but_not_this_one_leaves_its_day_unknown(images):
    fic = _coordinator()
    sensing = {"ndvi": 0.5, "observed_at": _day(0), "index_observations": images}
    (ndvi,) = fic.normalize_signals(fic.CollectorResult(raw={"sensing": sensing}))
    assert (ndvi.current, ndvi.observed_at) == (False, None)


@pytest.mark.unit
def test_a_field_whose_every_index_was_refused_rests_on_nothing(monkeypatch):
    _, refused = _live_signals(monkeypatch, ndvi=0.9, evidence={"ndvi": _seen(1, None)})
    _, absent = _live_signals(monkeypatch, evidence={})
    assert not refused.operational_truths
    assert refused.confidence == absent.confidence


@pytest.mark.unit
@pytest.mark.parametrize(
    "index,truth", [("ndvi", "lai"), ("bsi", "bare_soil_index"), ("si", "spectral_salinity")]
)
def test_a_share_below_the_limit_feeds_no_derived_truth_either(monkeypatch, index, truth):
    for share, told in ((0.55, False), (0.6, True)):
        own = {index: _seen(1, share)}
        _, state = _live_signals(monkeypatch, evidence=own, **{index: 0.4})
        assert (truth in state.operational_truths) is told


@pytest.mark.unit
@pytest.mark.parametrize("pct", [3, 99])
def test_cloud_of_subthreshold_image_cannot_move_radar_weight(monkeypatch, pct):
    signals, state = _live_signals(
        monkeypatch,
        ndvi=0.99,
        ndre=0.25,
        rvi=0.9,
        cloud_cover=90,
        evidence={
            "ndvi": _cloudy(1, pct) | {"field_valid_pixel_ratio": 0.59},
            "ndre": _cloudy(1, 3),
            "rvi": _seen(1),
        },
    )
    assert signals["cloud_cover"].value == 3
    assert state.operational_truths["crop_vigor"] == pytest.approx(0.575)


@pytest.mark.unit
@pytest.mark.parametrize("flag", [False, "false", 1])
def test_simulation_never_becomes_a_live_observation(monkeypatch, flag):
    adapters = _load("fia_sim", "services/sahool-platform/core/field_intelligence_adapters.py")
    reply = {"real_data": flag, "ndvi": 0.5, "evidence": {"ndvi": _seen(0)}}
    monkeypatch.setattr(adapters, "get_indices_sync", lambda *a, **k: reply)
    req = _coordinator().FieldRequest("f", lat=1, lon=1, tenant_id="t")
    assert adapters.sensing_adapter(req) is None


@pytest.mark.unit
def test_legacy_rejected_cloud_does_not_change_fusion():
    fic = _coordinator()
    seen = {"ndvi": _cloudy(1, 99) | {"field_valid_pixel_ratio": 0.59}, "ndre": _cloudy(1, 3)}
    raw = {"sensing": {"ndvi": 0.99, "ndre": 0.25, "index_evidence": seen}}
    signals = fic.normalize_signals(fic.CollectorResult(raw=raw))
    assert [s.value for s in signals if s.source == "cloud_cover"] == [3]
