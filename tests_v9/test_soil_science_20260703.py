"""test_soil_science_20260703.py — تفسير التربة (قوام USDA + ملاءمة محصول + SoilGrids).

يسدّ فجوة حقيقيّة مُستلهَمة من بحث OpenFarm/SoilGrids: soil-service كان يخزّن قراءات
الحسّاسات فقط دون تفسير زراعيّ. يغطّي:
  • ``soil_science`` (نقيّ): تصنيف قوام USDA + ملاءمة محصول شفّافة (Liebig min).
  • ``soilgrids_client``: استخراج/تحويل خصائص SoilGrids + فشل ناعم (لا اختراع).
  • نقطتا HTTP (/v1/soil/suitability · /v1/soil/soilgrids) — importorskip للتبعيّات.

الوحدتان النقيّتان تُحمَّلان مباشرةً من مجلّد الخدمة (كما يفعل حارس التفكيك).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SVC = Path(__file__).resolve().parents[1] / "services" / "soil-service"


def _load_isolated(unique_name: str, filename: str):
    """يحمّل وحدة قائمة بذاتها من مجلّد الخدمة باسم فريد **دون لمس sys.path** —
    يتفادى تصادم أسماء الوحدات العامّة (main/db_persist/routers) عبر الخدمات."""
    spec = importlib.util.spec_from_file_location(unique_name, _SVC / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


soil_science = _load_isolated("soil_science_under_test", "soil_science.py")
soilgrids_client = _load_isolated("soilgrids_client_under_test", "soilgrids_client.py")


@pytest.fixture(autouse=True)
def _preserve_sibling_main():
    """يستعيد أيّ وحدة عامّة الاسم (main/routers لخدمة أخرى) بعد كلّ اختبار — عزل صادق."""

    def _keys():
        return [
            k
            for k in sys.modules
            if k in ("main", "router_registry", "routers", "db_persist") or k.startswith("routers.")
        ]

    saved = {k: sys.modules[k] for k in _keys()}
    yield
    for k in _keys():
        sys.modules.pop(k, None)
    sys.modules.update(saved)
    while str(_SVC) in sys.path:
        sys.path.remove(str(_SVC))


# ── قوام USDA (نقاط مرجعيّة قياسيّة) ─────────────────────────────────────────────
@pytest.mark.parametrize(
    "clay,sand,silt,expected",
    [
        (50, 20, 30, "clay"),
        (5, 90, 5, "sand"),
        (8, 84, 8, "loamy sand"),
        (15, 60, 25, "sandy loam"),
        (20, 40, 40, "loam"),
        (15, 20, 65, "silt loam"),
        (10, 5, 85, "silt"),
        (30, 55, 15, "sandy clay loam"),
        (32, 33, 35, "clay loam"),
        (30, 20, 50, "silty clay loam"),
        (35, 50, 15, "sandy clay"),
        (45, 10, 45, "silty clay"),
    ],
)
def test_usda_texture_reference_points(clay, sand, silt, expected):
    assert soil_science.usda_texture_class(clay, sand, silt)["key"] == expected


def test_texture_normalizes_and_validates():
    # مجموع ≠ 100 يُطبَّع.
    assert soil_science.usda_texture_class(60, 60, 60)["clay"] == pytest.approx(33.3, abs=0.1)
    with pytest.raises(ValueError):
        soil_science.usda_texture_class(-1, 50, 51)
    with pytest.raises(ValueError):
        soil_science.usda_texture_class(0, 0, 0)


# ── ملاءمة المحصول (قواعد شفّافة) ────────────────────────────────────────────────
def test_suitability_optimal_is_excellent():
    r = soil_science.crop_suitability(crop="wheat", ph=6.8, ec=1.0, texture_key="loam")
    assert r["score"] == 1.0 and r["rating_ar"] == "ممتاز"


def test_suitability_liebig_minimum_governs():
    # الملوحة العالية هي العامل المُقيِّد رغم مثاليّة pH/القوام.
    r = soil_science.crop_suitability(crop="tomato", ph=6.4, ec=2.5, texture_key="loam")
    assert r["score"] == 0.0
    assert r["limiting_ar"] == "الملوحة (EC)"


def test_date_palm_tolerates_salinity_better_than_tomato():
    dp = soil_science.crop_suitability(crop="date_palm", ph=8.0, ec=9.0, texture_key="sandy loam")
    tom = soil_science.crop_suitability(crop="tomato", ph=8.0, ec=9.0, texture_key="sandy loam")
    assert dp["score"] > tom["score"], "النخيل أكثر تحمّلاً للملوحة من الطماطم"


def test_suitability_missing_data_is_honest():
    r = soil_science.crop_suitability(crop="wheat")
    assert r["score"] is None and "غير كافية" in r["rating_ar"]


def test_unknown_crop_raises():
    with pytest.raises(ValueError):
        soil_science.crop_suitability(crop="banana", ph=6.0)


def test_rank_crops_orders_by_score_desc():
    ranked = soil_science.rank_crops(ph=8.0, ec=10.0, texture_key="sandy loam")
    scores = [r["score"] for r in ranked if r["score"] is not None]
    assert scores == sorted(scores, reverse=True)
    assert ranked[0]["crop"] == "date_palm"  # الأنسب لتربة مالحة رمليّة قلويّة


# ── عميل SoilGrids (استخراج + فشل ناعم) ──────────────────────────────────────────
def _sg_payload():
    def layer(name, mean):
        return {"name": name, "depths": [{"label": "0-5cm", "values": {"mean": mean}}]}

    return {
        "properties": {
            "layers": [
                layer("clay", 250),  # 25.0%
                layer("sand", 400),  # 40.0%
                layer("silt", 350),  # 35.0%
                layer("phh2o", 72),  # pH 7.2
                layer("soc", 150),  # 1.5%
                layer("cec", 180),  # 180 mmol(c)/kg
            ]
        }
    }


def test_soilgrids_extract_converts_units():
    props = soilgrids_client._extract(_sg_payload())
    assert props["clay_pct"] == 25.0
    assert props["ph"] == 7.2
    assert props["soc_pct"] == 1.5
    # 180 mmol(c)/kg is 18 cmol(c)/kg, the unit lab CEC uses (it was left at 180).
    assert props["cec"] == 18.0
    assert soilgrids_client.UNITS["cec"] == "cmol(c)/kg"


def test_soilgrids_extract_empty_returns_none():
    assert soilgrids_client._extract({"properties": {"layers": []}}) is None
    assert soilgrids_client._extract({}) is None


class _FakeResp:
    def __init__(self, status_code, payload=None, raise_exc=None):
        self.status_code = status_code
        self._payload = payload
        self._raise = raise_exc

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    def get(self, url, params=None):
        if self._exc:
            raise self._exc
        return self._resp


def test_fetch_soil_properties_success_with_injected_client():
    cli = _FakeClient(resp=_FakeResp(200, _sg_payload()))
    out = soilgrids_client.fetch_soil_properties(46.0, 24.0, client=cli)
    assert out is not None and out["source"] == "soilgrids"
    assert out["properties"]["clay_pct"] == 25.0


_POINT_LAYER = {
    "depth_label": "0-5cm",
    "depth_cm_from": 0,
    "depth_cm_to": 5,
    "statistic": "mean",
    "uncertainty": "not_requested",
    "nominal_resolution_m": 250,
    "evidence_level": "modelled",
}


def test_soilgrids_point_data_says_which_layer_and_that_no_uncertainty_was_requested():
    # F-SN-05: the point query asks for the 0-5 cm mean only; the result must say so
    # instead of returning flat properties a consumer could read as root-zone values.
    cli = _FakeClient(resp=_FakeResp(200, _sg_payload()))
    out = soilgrids_client.fetch_soil_properties(46.0, 24.0, client=cli)
    assert out["layer"] == _POINT_LAYER
    assert out["units"]["cec"] == "cmol(c)/kg" and out["properties"]["cec"] == 18.0


def test_fetch_soil_properties_failsoft_on_error():
    # تعذّر وصول ⇒ None.
    assert (
        soilgrids_client.fetch_soil_properties(
            46.0, 24.0, client=_FakeClient(exc=RuntimeError("boom"))
        )
        is None
    )
    # ردّ غير 2xx ⇒ None.
    assert (
        soilgrids_client.fetch_soil_properties(46.0, 24.0, client=_FakeClient(resp=_FakeResp(500)))
        is None
    )


# ── نقاط HTTP (importorskip fastapi + asyncpg) ──────────────────────────────────
def _load_soil_main(monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("asyncpg")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-token")
    while str(_SVC) in sys.path:
        sys.path.remove(str(_SVC))
    sys.path.insert(0, str(_SVC))
    for name in ("main", "router_registry", "routers", "routers.soil_profile", "routers.modbus"):
        sys.modules.pop(name, None)
    import main

    return main


def test_suitability_endpoint_requires_token(monkeypatch):
    main = _load_soil_main(monkeypatch)
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    r = client.post("/v1/soil/suitability", json={"clay": 25, "sand": 40, "silt": 35, "ph": 7.0})
    assert r.status_code == 401  # لا توكن ⇒ يُرفَض


def test_suitability_endpoint_returns_texture_and_crops(monkeypatch):
    main = _load_soil_main(monkeypatch)
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    r = client.post(
        "/v1/soil/suitability",
        json={"clay": 25, "sand": 40, "silt": 35, "ph": 7.0, "ec": 1.0},
        headers={"X-Agent-Token": "test-token"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["texture"]["key"] == "loam"
    assert body["crops"] and all("score" in c for c in body["crops"])


def test_soilgrids_endpoint_503_when_unavailable(monkeypatch):
    main = _load_soil_main(monkeypatch)
    import soilgrids_client as sgc

    # الموجِّه يستعلم عبر ``query_soil_properties`` (نتيجةٌ مُصنَّفة) لا ``fetch_soil_properties``
    # — فترقيعُ الأخيرة كان سيترك الاختبارَ يتّصل بـISRIC فعلاً.
    monkeypatch.setattr(
        sgc,
        "query_soil_properties",
        lambda lon, lat: {"outcome": "unavailable", "reason": "timeout"},
    )
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    r = client.get("/v1/soil/soilgrids?lon=46&lat=24", headers={"X-Agent-Token": "test-token"})
    assert r.status_code == 503
    assert r.json()["detail"]["error"] == "soilgrids_unavailable"
    assert r.json()["detail"]["reason"] == "timeout"


def test_soilgrids_endpoint_404_when_the_point_is_masked(monkeypatch):
    """ISRIC أجاب 200 بلا قيم (قِيس حيّاً على صنعاء) ⇒ 404 «لا تغطية» لا 503 «متعذّر»."""
    main = _load_soil_main(monkeypatch)
    import soilgrids_client as sgc

    monkeypatch.setattr(sgc, "query_soil_properties", lambda lon, lat: {"outcome": "no_coverage"})
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    r = client.get("/v1/soil/soilgrids?lon=44.2&lat=15.35", headers={"X-Agent-Token": "test-token"})
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "soilgrids_no_coverage"


def test_soilgrids_endpoint_answers_pending_instead_of_holding_the_caller(monkeypatch):
    """مزوّدٌ بطيء ⇒ 503 ``soilgrids_pending`` + Retry-After ضمن انتظارٍ قصير، لا انتظارَ المزوّد."""
    import threading

    main = _load_soil_main(monkeypatch)
    import routers.soil_profile as sp
    import soilgrids_client as sgc

    gate = threading.Event()

    def slow(lon, lat):
        gate.wait(5)
        return {"outcome": "no_coverage"}

    monkeypatch.setattr(sgc, "query_soil_properties", slow)
    monkeypatch.setattr(sp, "_ROUTE_WAIT_S", 0.05)
    from fastapi.testclient import TestClient

    try:
        client = TestClient(main.app)
        r = client.get(
            "/v1/soil/soilgrids?lon=43.33&lat=14.2", headers={"X-Agent-Token": "test-token"}
        )
        assert r.status_code == 503
        assert r.json()["detail"]["error"] == "soilgrids_pending"
        assert r.headers.get("retry-after") == "30"
    finally:
        gate.set()


def test_soilgrids_endpoint_200_with_data(monkeypatch):
    main = _load_soil_main(monkeypatch)
    import soilgrids_client as sgc

    monkeypatch.setattr(
        sgc,
        "query_soil_properties",
        lambda lon, lat: {
            "outcome": "ok",
            "data": {
                "source": "soilgrids",
                "lon": lon,
                "lat": lat,
                "properties": {"clay_pct": 25.0, "sand_pct": 40.0, "silt_pct": 35.0, "ph": 7.0},
            },
        },
    )
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    r = client.get("/v1/soil/soilgrids?lon=46&lat=24", headers={"X-Agent-Token": "test-token"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "soilgrids"
    assert body["texture"]["key"] == "loam"
    assert body["crops"]
    # F-SN-05: even a cached payload stored before the layer field existed answers with it.
    assert body["layer"] == _POINT_LAYER
    assert body["units"] == {"clay_pct": "%", "sand_pct": "%", "silt_pct": "%", "ph": "pH"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# ── ``ec`` is soil ECe: other EC quantities / metadata are refused, not dropped ──
# Measured on main: the request took an untyped ``ec`` and silently dropped any
# method/medium field, so a 1:5 extract or a sensor's bulk EC was scored against ECe
# crop tolerances. Same treatment as the platform's ``/api/v1/crop-suitability``.
def test_suitability_names_the_ece_quantity_it_scored(monkeypatch):
    main = _load_soil_main(monkeypatch)
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    for body in ({"ph": 7.0, "ec": 1.0}, {"ph": 7.0, "ec": 1.0, "ec_quantity": "soil_ece"}):
        r = client.post("/v1/soil/suitability", json=body, headers={"X-Agent-Token": "test-token"})
        assert r.status_code == 200, r.text
        assert r.json()["ec_quantity"] == "soil_ece"


@pytest.mark.parametrize(
    "extra",
    [
        {"ec_quantity": "soil_water_1_5"},
        {"ec_quantity": "bulk_ec"},
        {"ec_method": "soil_water_1_5"},
        {"ec_medium": "irrigation_water"},
    ],
)
def test_suitability_refuses_other_ec_quantities_or_metadata(monkeypatch, extra):
    main = _load_soil_main(monkeypatch)
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    r = client.post(
        "/v1/soil/suitability",
        json={"ph": 7.0, "ec": 1.0, **extra},
        headers={"X-Agent-Token": "test-token"},
    )
    assert r.status_code == 422, r.text


def test_soil_suitability_rejects_booleans_before_float_coercion(monkeypatch):
    from fastapi.testclient import TestClient

    client = TestClient(_load_soil_main(monkeypatch).app)
    for key in ("ec", "ph", "sand", "clay", "silt"):
        response = client.post(
            "/v1/soil/suitability",
            json={key: False},
            headers={"X-Agent-Token": "test-token"},
        )
        assert response.status_code == 422
