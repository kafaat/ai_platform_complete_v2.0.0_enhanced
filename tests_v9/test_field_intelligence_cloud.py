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
