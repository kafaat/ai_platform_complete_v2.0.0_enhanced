"""اختبار وحدة لاشتقاق TAW الديناميكيّ من عمق الجذور Zr في نقطة توأم المياه — بلا قاعدة.

يقفل الصدق المنهجيّ لربط Zr بحساب الاستنزاف (Bundle B):
  - TAW المُشتقّ **يزيد مع عمر المحصول** (جذور أعمق ⇒ خزّان أعمق) — FAO-56 §8 + Eq.82.
  - تمرير ``taw_mm`` صراحةً ⇒ ``taw_source == "request"`` (حفظ السلوك القائم تماماً، لا انحدار).
  - بطاقة محصول مفقودة + لا ``taw_mm`` ⇒ ``ValueError`` (يُترجَم 422 يطلب taw_mm صريحاً، لا تخمين).

يُختبَر المنطق النقيّ ``resolve_taw_raw`` (الذي يحقنه الراوتر) دون DB. استيراد ``api.*`` ملفوف
بـtry/except → ``pytest.skip(allow_module_level=True)`` (نمط ``test_etc_dual_weather.py``) كي لا يكسر
وظيفة CI «Unit Tests» الأدنى (بلا تبعيّات المنصّة)؛ تُغطّى في «Platform Unit Tests».
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

try:
    import api.main  # noqa: E402, F401 — تهيئة كاملة تسجّل الراوترات وتحلّ الاستيراد الدائريّ
    from api.routers.water_twin import FieldWaterTwinRequest, resolve_taw_raw  # noqa: E402
except Exception:  # noqa: BLE001 — تبعيّات المنصّة غير متوفّرة (بيئة Unit Tests الأدنى)
    pytest.skip("platform/api deps unavailable (minimal Unit Tests env)", allow_module_level=True)


def test_dynamic_taw_increases_with_age():
    """TAW المُشتقّ من Zr يزيد مع العمر (جذور أعمق) ثمّ يستقرّ عند العمق الأقصى."""
    req = FieldWaterTwinRequest(zr_min=0.10, zr_max=1.0, texture="loam")
    taw_young, _, meta_young = resolve_taw_raw(req, "قمح", 5)
    taw_mid, _, meta_mid = resolve_taw_raw(req, "قمح", 20)
    taw_max, _, _ = resolve_taw_raw(req, "قمح", 200)
    assert taw_young < taw_mid < taw_max  # نموّ رتيب قبل التشبّع
    # المصدر مُعلَن + عمق الجذور المُشتقّ مكشوف (شفافيّة) + عمق أعمق لعمر أكبر.
    assert meta_young["taw_source"] == "dynamic_zr"
    assert meta_young["root_depth_m"] < meta_mid["root_depth_m"]
    assert any("معايرة" in n for n in meta_young["notes"])  # صدق: Zr/θ تقديريّة


def test_dynamic_raw_is_fraction_of_taw():
    """RAW المُشتقّ = p·TAW عند غياب raw_mm (نسبة الاستنزاف المسموح)."""
    req = FieldWaterTwinRequest(zr_min=0.10, zr_max=1.0, raw_fraction=0.5)
    taw, raw, _ = resolve_taw_raw(req, "قمح", 30)
    assert raw == pytest.approx(taw * 0.5)


def test_explicit_taw_preserves_behavior():
    """تمرير taw_mm/raw_mm صراحةً ⇒ القيم كما هي + source=request (لا انحدار، لا اشتقاق)."""
    req = FieldWaterTwinRequest(taw_mm=120.0, raw_mm=60.0)
    taw, raw, meta = resolve_taw_raw(req, "قمح", 30)
    assert (taw, raw) == (120.0, 60.0)
    assert meta["taw_source"] == "request"
    assert meta["root_depth_m"] is None


def test_explicit_taw_default_raw_fraction():
    """taw_mm صريح بلا raw_mm ⇒ RAW = taw·raw_fraction، والمصدر يبقى request."""
    req = FieldWaterTwinRequest(taw_mm=100.0, raw_fraction=0.4)
    taw, raw, meta = resolve_taw_raw(req, "قمح", 30)
    assert (taw, raw) == (100.0, 40.0)
    assert meta["taw_source"] == "request"


def test_missing_card_without_taw_raises():
    """بطاقة محصول مفقودة + لا taw_mm ⇒ ValueError صادق (يصير 422 يطلب taw_mm)."""
    req = FieldWaterTwinRequest()  # لا taw_mm
    with pytest.raises(ValueError, match="taw_mm"):
        resolve_taw_raw(req, "نبات وهميّ", 30)
    with pytest.raises(ValueError, match="taw_mm"):
        resolve_taw_raw(req, None, 30)


def test_missing_age_without_taw_raises():
    """بطاقة موجودة لكن العمر مفقود (لا تاريخ زراعة) + لا taw_mm ⇒ ValueError يطلب taw_mm."""
    req = FieldWaterTwinRequest()
    with pytest.raises(ValueError, match="taw_mm"):
        resolve_taw_raw(req, "قمح", None)


def test_scenario_route_reaches_fao56_early_water_order():
    from api.routers.scenario import WaterTwinRequest, scenario_water_twin

    req = WaterTwinRequest(
        taw_mm=39,
        raw_mm=23,
        initial_depletion_mm=23,
        days=[{"etc_mm": 4.5 * 1.21, "irrigation_mm": 40, "wetting_before_et": True}],
    )
    result = scenario_water_twin(req, user=None)
    assert result["baseline"]["states"][0]["wetting_order"] == "before_et"
    assert result["baseline"]["final_depletion_mm"] == pytest.approx(5.45, abs=0.01)
    assert result["baseline"]["states"][0]["deep_percolation_mm"] == 17


@pytest.mark.parametrize("bad", [True, float("inf"), float("nan")])
def test_twin_request_rejects_nonfinite_or_boolean_input(bad):
    from api.routers.scenario import WaterTwinRequest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        WaterTwinRequest(taw_mm=100, raw_mm=50, days=[{"etc_mm": 5}], scale_factor=bad)
    with pytest.raises(ValidationError):
        FieldWaterTwinRequest(scale_factor=bad)
    with pytest.raises(ValidationError):
        WaterTwinRequest(taw_mm=100, raw_mm=50, days=[{"etc_mm": bad}])


def test_scenario_route_returns_422_on_mixed_order():
    from api.routers.scenario import WaterTwinRequest, scenario_water_twin
    from fastapi import HTTPException

    req = WaterTwinRequest(
        taw_mm=100,
        raw_mm=50,
        initial_depletion_mm=23,
        days=[
            {"etc_mm": 5, "irrigation_mm": 10},
            {"etc_mm": 5, "rain_mm": 20, "wetting_before_et": True},
        ],
        scenario_kind="delay",
        delay_days=1,
    )
    with pytest.raises(HTTPException) as exc:
        scenario_water_twin(req, user=None)
    assert exc.value.status_code == 422


def test_scenario_http_refuses_overflow_and_accepts_explicit_fao_order():
    from api.routers import scenario
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(scenario.router)
    app.dependency_overrides[scenario.get_current_user] = lambda: None
    with TestClient(app, raise_server_exceptions=False) as client:
        path = "/api/v1/scenario/water-twin"
        bad = client.post(
            path,
            content='{"taw_mm":100,"raw_mm":50,"days":[{"etc_mm":5}],"scenario_kind":"scale","scale_factor":1e309}',
            headers={"Content-Type": "application/json"},
        )
        assert bad.status_code == 422, bad.text
        good = client.post(
            path,
            json={
                "taw_mm": 39,
                "raw_mm": 23,
                "initial_depletion_mm": 23,
                "days": [{"etc_mm": 4.5 * 1.21, "irrigation_mm": 40, "wetting_before_et": True}],
            },
        )
        assert good.status_code == 200, good.text
        day = good.json()["baseline"]["states"][0]
        assert day["wetting_order"] == "before_et"
        assert day["depletion_mm"] == pytest.approx(5.45, abs=0.01)
        assert day["deep_percolation_mm"] == 17


async def test_the_fields_own_twin_follows_the_stated_wetting_order(monkeypatch):
    from api import platform_runtime
    from api.routers.water_twin import field_water_twin

    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    end = {}
    for early in (True, False):
        req = FieldWaterTwinRequest(
            taw_mm=39,
            raw_mm=23,
            initial_depletion_mm=23,
            daily_etc_mm=5.445,
            baseline_irrigation_mm=40,
            horizon_days=1,
            wetting_before_et=early,
        )
        result = await field_water_twin(req=req, field_id="f", user=None)
        end[early] = result["baseline"]["final_depletion_mm"]
    assert end == {True: pytest.approx(5.45, abs=0.01), False: 0.0}


def test_an_explicit_scenario_keeps_its_own_wetting_order():
    from api.routers.scenario import WaterTwinRequest, scenario_water_twin

    req = WaterTwinRequest(
        taw_mm=39,
        raw_mm=23,
        initial_depletion_mm=23,
        days=[{"etc_mm": 5, "irrigation_mm": 40}],
        scenario_kind="explicit",
        scenario_days=[{"etc_mm": 5, "irrigation_mm": 40, "wetting_before_et": True}],
    )
    out = scenario_water_twin(req, user=None)
    ends = [out[k]["states"][0]["depletion_mm"] for k in ("baseline", "scenario")]
    assert ends == [0.0, 5.0]


@pytest.mark.parametrize("texture", ["bogus", "", "   ", "silty clay loam"])
def test_dynamic_taw_rejects_unknown_texture(texture):
    with pytest.raises(ValueError, match="texture"):
        resolve_taw_raw(FieldWaterTwinRequest(texture=texture), "قمح", 30)


def test_dynamic_taw_labels_default_texture():
    _, _, meta = resolve_taw_raw(FieldWaterTwinRequest(), "قمح", 30)
    assert any("loam" in n for n in meta["notes"])


def test_dynamic_taw_normalizes_known_alias():
    underscored = FieldWaterTwinRequest(texture="sandy_loam")
    spaced = FieldWaterTwinRequest(texture="sandy loam")
    assert resolve_taw_raw(underscored, "قمح", 30) == resolve_taw_raw(spaced, "قمح", 30)


def test_explicit_taw_does_not_depend_on_texture():
    req = FieldWaterTwinRequest(taw_mm=120, raw_mm=60, texture="bogus")
    taw, raw, meta = resolve_taw_raw(req, "قمح", 30)
    assert (taw, raw) == (120, 60)
    assert meta == {"taw_source": "request", "root_depth_m": None, "notes": []}
