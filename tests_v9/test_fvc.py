"""Unit tests: Fractional Vegetation Cover (FVC) — raster-service.

يحرس الفجوة المُسدَّة: النظام يحسب LAI (كثافة الأوراق 3D) لكن ليس FVC (نسبة تغطية
الأرض 2D). هذه الاختبارات تُثبت دقّة صيغة نموذج البكسل الثنائي، الطرق الثلاث،
كشف التصحّر، وصدق فجوات السحاب — وأنّ نقطة /fvc/compute مربوطة بحدّ حجم.
"""

from __future__ import annotations

import importlib.util
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _load_fvc():
    spec = importlib.util.spec_from_file_location(
        "fvc", os.path.join(ROOT, "services/raster-service/fvc.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.unit
def test_formula_exact_dimidiate():
    """soil→0، mid→0.5، veg→1 (نموذج البكسل الثنائي)."""
    fvc = _load_fvc()
    res = fvc.compute_fvc([[0.1, 0.5, 0.9]], method="dynamic_range", ndvi_soil=0.1, ndvi_veg=0.9)
    assert res["fvc_grid"][0] == [0.0, 0.5, 1.0]


@pytest.mark.unit
def test_cumulative_frequency_adaptive_endmembers():
    fvc = _load_fvc()
    grid = [[round(0.05 + 0.8 * ((r * 8 + c) / 63), 3) for c in range(8)] for r in range(8)]
    res = fvc.compute_fvc(grid, method="cumulative_frequency")
    assert res["ndvi_soil"] < res["ndvi_veg"]  # 5% < 95%
    assert 0.0 <= res["stats"]["min"] and res["stats"]["max"] <= 1.0


@pytest.mark.unit
def test_desertification_detection():
    fvc = _load_fvc()
    res = fvc.compute_fvc([[0.08] * 8 for _ in range(8)], method="global_constant")
    assert res["classification"] == "low_cover"
    assert res["areas"]["desertification_pct"] > 50
    assert "تصحّر" in res["interpretation_ar"]


@pytest.mark.unit
def test_cloud_gap_honesty_and_low_contrast_note():
    fvc = _load_fvc()
    res = fvc.compute_fvc([[0.5, None, 0.6], [None, 0.55, 0.5]], method="global_constant")
    assert res["valid_pixels"] == 4
    assert res["fvc_grid"][0][1] is None  # الفجوة محفوظة
    uniform = fvc.compute_fvc([[0.4] * 4 for _ in range(4)], method="cumulative_frequency")
    assert uniform["note"] is not None  # حقل موحّد ⇒ note صريحة


@pytest.mark.unit
def test_deterministic_and_input_validation():
    fvc = _load_fvc()
    grid = [[0.2, 0.7], [0.3, 0.8]]
    assert fvc.compute_fvc(grid) == fvc.compute_fvc(grid)
    with pytest.raises(ValueError):
        fvc.compute_fvc(grid, method="nope")
    with pytest.raises(ValueError):
        fvc.compute_fvc(grid, method="dynamic_range")  # بلا قيم طرفيّة


@pytest.mark.unit
def test_endpoint_wired_with_size_cap():
    # بعد تفكيك main.py: النقطة قد تكون @router في routers/ — نمسح main + routers معاً.
    from raster_route_source import raster_combined_source

    main = raster_combined_source(ROOT)
    assert '@router.post("/v1/fvc/compute")' in main or '@app.post("/v1/fvc/compute")' in main, (
        "نقطة /fvc/compute مفقودة"
    )
    assert "MAX_CHANGE_GRID_CELLS" in main and "status_code=413" in main, "حدّ الحجم مفقود"


@pytest.mark.unit
@pytest.mark.parametrize(
    "valid,low,expected",
    [
        (0, 0, False),
        (49, 25, False),
        (50, 19, False),
        (50, 20, True),
        (60, 24, True),
        (100, 40, True),
    ],
)
def test_fvc_producer_alert_consumer_preserves_valid_pixel_denominator(valid, low, expected):
    spec = importlib.util.spec_from_file_location(
        "fvc_alert_engine", os.path.join(ROOT, "services/sahool-platform/core/alert_engine.py")
    )
    alert_engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(alert_engine)
    grid = [[0.1] * low + [0.9] * (valid - low) + [None] * (100 - valid)]
    result = _load_fvc().compute_fvc(grid, method="dynamic_range", ndvi_soil=0.1, ndvi_veg=0.9)
    expected_low = round(100 * low / valid, 2) if valid else 0
    assert result["valid_pixels"] == valid
    assert result["total_pixels"] == 100
    assert result["coverage_pct"] == valid
    assert result["areas"]["desertification_pct"] == expected_low
    assert result["percentage_denominator"] == "valid_pixels"
    if expected_low >= 5:
        assert "البكسلات الصالحة" in result["interpretation_ar"]
        assert "من الحقل" not in result["interpretation_ar"]
    if not valid:
        assert "لا بكسلات صالحة" in result["interpretation_ar"]
    alerts = alert_engine.evaluate_alerts(None, fvc_result=result)
    assert bool(alerts) is expected
    if expected:
        assert len(alerts) == 1
        assert alerts[0]["desertification_pct"] == expected_low
        assert alerts[0]["percentage_denominator"] == result["percentage_denominator"]
        assert alerts[0]["coverage_pct"] == valid
        assert "البكسلات الصالحة" in alerts[0]["message_ar"]


@pytest.mark.unit
def test_fvc_http_response_reaches_alert_consumer(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    raster = os.path.join(ROOT, "services/raster-service")
    monkeypatch.syspath_prepend(raster)
    spec = importlib.util.spec_from_file_location(
        "fvc_http_analysis", os.path.join(raster, "routers/analysis.py")
    )
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)
    # Synthetic local-only token; retain the route's actual authentication check.
    token = "fvc-contract-test-only"
    monkeypatch.setattr(analysis, "AGENT_TOKEN", token)
    app = FastAPI()
    app.include_router(analysis.router)
    with TestClient(app) as client:
        response = client.post(
            "/v1/fvc/compute",
            headers={"X-Agent-Token": token},
            json={
                "field_id": "synthetic-field",
                "date": "2026-01-01",
                "ndvi_grid": [[0.1] * 24 + [0.9] * 36 + [None] * 40],
                "method": "dynamic_range",
                "ndvi_soil": 0.1,
                "ndvi_veg": 0.9,
            },
        )
    assert response.status_code == 200
    result = response.json()
    assert result["field_id"] == "synthetic-field"
    assert result["date"] == "2026-01-01"
    assert result["assessment_status"] == "assessed"
    assert result["assessment_reason"] is None
    assert result["percentage_denominator"] == "valid_pixels"
    assert result["coverage_pct"] == 60
    assert result["areas"]["desertification_pct"] == 40
    spec = importlib.util.spec_from_file_location(
        "fvc_http_consumer", os.path.join(ROOT, "services/sahool-platform/core/alert_engine.py")
    )
    consumer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(consumer)
    alerts = consumer.evaluate_alerts(None, fvc_result=result)
    assert len(alerts) == 1
    assert alerts[0]["coverage_pct"] == 60
    assert alerts[0]["desertification_pct"] == 40
    assert alerts[0]["percentage_denominator"] == "valid_pixels"


@pytest.mark.unit
@pytest.mark.parametrize(
    "grid,kwargs,reason",
    [
        ([[0.4] * 100], {"method": "cumulative_frequency"}, "insufficient_ndvi_contrast"),
        (
            [[0.4] * 50 + [0.4001] * 50],
            {"method": "cumulative_frequency"},
            "insufficient_ndvi_contrast",
        ),
        ([[None] * 100], {"method": "global_constant"}, "no_valid_pixels"),
    ],
)
def test_fvc_unassessable_observation_cannot_trigger_alert(grid, kwargs, reason):
    result = _load_fvc().compute_fvc(grid, **kwargs)
    assert result["assessment_status"] == "not_assessable"
    assert result["assessment_reason"] == reason
    if reason == "insufficient_ndvi_contrast":
        assert "تعذّر تقييم" in result["interpretation_ar"]
        assert "تصحّر محتمل" not in result["interpretation_ar"]
        assert "مؤشّر تصحّر" not in result["interpretation_ar"]
    spec = importlib.util.spec_from_file_location(
        "fvc_quality_consumer", os.path.join(ROOT, "services/sahool-platform/core/alert_engine.py")
    )
    consumer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(consumer)
    assert consumer.evaluate_alerts(None, fvc_result=result) == []


@pytest.mark.unit
def test_fvc_uniform_bare_field_with_fixed_endmembers_remains_assessable():
    result = _load_fvc().compute_fvc([[0.08] * 100], method="global_constant")
    assert result["assessment_status"] == "assessed"
    assert result["assessment_reason"] is None
    assert result["areas"]["desertification_pct"] == 100
    spec = importlib.util.spec_from_file_location(
        "fvc_fixed_consumer", os.path.join(ROOT, "services/sahool-platform/core/alert_engine.py")
    )
    consumer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(consumer)
    assert consumer.evaluate_alerts(None, fvc_result=result)[0]["code"] == "desertification"


@pytest.mark.unit
def test_fvc_high_cover_share_uses_valid_pixels_as_denominator():
    # F6: both area shares are over valid pixels, as percentage_denominator says. With half
    # the grid NaN, 30 high-cover pixels of 50 valid are 60%, not 30% of all 100.
    grid = [[0.9] * 30 + [0.1] * 20 + [float("nan")] * 50]
    result = _load_fvc().compute_fvc(grid, method="dynamic_range", ndvi_soil=0.1, ndvi_veg=0.9)
    assert result["valid_pixels"] == 50
    assert result["total_pixels"] == 100
    assert result["percentage_denominator"] == "valid_pixels"
    assert result["areas"]["high_cover_pct"] == 60.0
    assert result["areas"]["desertification_pct"] == 40.0


@pytest.mark.unit
def test_fvc_high_cover_share_excludes_pixels_exactly_at_the_threshold():
    # F6 boundary: high cover is strictly above _HIGH_ABOVE (0.6). With soil 0 and vegetation
    # 1 the FVC equals the NDVI, so 0.6 sits exactly on the threshold and 0.61 just above it.
    fvc = _load_fvc()
    assert fvc._HIGH_ABOVE == 0.6
    grid = [[0.6] * 10 + [0.61] * 10 + [0.5] * 30 + [float("nan")] * 50]
    result = fvc.compute_fvc(grid, method="dynamic_range", ndvi_soil=0.0, ndvi_veg=1.0)
    assert result["valid_pixels"] == 50
    assert result["areas"]["high_cover_pct"] == 20.0
