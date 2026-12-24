"""Fertilizer VRA carries an explicit nutrient/product basis, never a default rate.

Measured on main: ``generate_vra_prescription`` for ``product_type=fertilizer``
read ``base_rate`` (default 120) as "kg_ha" of nothing in particular, so urea
46-0-0 and ammonium nitrate 34-0-0 got the same 120 kg/ha (35 % more N in the
first); ``unit="kgN/ha"`` was refused, leaving no way to state a nutrient basis.
The ISOXML preview wrote kg/ha into DDI 0006, whose unit is mg/m².
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import prescription_export_adapters as E  # noqa: E402
from services.ai_agronomist import vra_prescription_engine as V  # noqa: E402

_G = {"type": "Polygon", "coordinates": [[[44.0, 16.0], [44.1, 16.0], [44.1, 16.1], [44.0, 16.0]]]}


def _run(evidence_context=None, **extra):
    zones = [
        {"zone_id": "z1", "productivity_class": "high", "geometry": _G, "area_ha": 2.0},
        {"zone_id": "z2", "productivity_class": "medium", "geometry": _G, "area_ha": 2.0},
    ]
    params = {
        "product_type": "fertilizer",
        "zones": zones,
        "allow_estimated": True,
        "crop": "wheat",
    }
    return V.generate_vra_prescription(
        {**params, **extra}, field_id="f1", evidence_context=evidence_context
    )


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"base_rate": 120, "product_name": "urea 46-0-0"},  # no basis declared
        {"rate_basis": "product", "base_rate": 120},  # no product reference
        {"rate_basis": "product", "product_ref": "urea"},  # no rate
        {"nutrient": "N", "nutrient_rate": 120},  # no grade
        {"nutrient": "P", "nutrient_rate": 40, "product_grade_pct": 46},  # elemental P
        {"nutrient": "N", "nutrient_rate": 120, "product_grade_pct": 146},
        {"nutrient": "N", "nutrient_rate": 120, "product_grade_pct": 46, "base_rate": 120},
    ],
)
def test_fertilizer_without_a_complete_basis_is_blocked_not_a_default_number(extra):
    out = _run(**extra)
    assert out["vra_prescription"] is None
    assert out["prescription_zones"] == []
    assert out["readiness_gate"]["status"] == "blocked"
    assert out["readiness_gate"]["required_before_vra"]


def test_nutrient_basis_converts_to_product_once_with_the_grade():
    urea = _run(nutrient="N", nutrient_rate=92, product_grade_pct=46, product_ref="urea")
    an = _run(nutrient="n", nutrient_rate=92, product_grade_pct=34, product_ref="AN 34-0-0")
    zu, za = urea["prescription_zones"][0], an["prescription_zones"][0]
    assert zu["rate"] == 200.0 and zu["unit"] == "kg_ha"  # 92 / 0.46
    assert za["rate"] == pytest.approx(270.59, abs=0.01)  # 92 / 0.34
    for z in (zu, za):
        assert z["rate_basis"] == "product"
        assert z["nutrient"] == "N"
        assert z["nutrient_rate_kg_ha"] == 92.0
    assert zu["product_grade_pct"] == 46.0 and zu["product_ref"] == "urea"
    # medium zone: the factor applies to the nutrient and the product alike
    m = urea["prescription_zones"][1]
    assert m["nutrient_rate_kg_ha"] == round(92 * 0.82, 2)
    assert m["rate"] == round(200 * 0.82, 2)
    meta = urea["vra_prescription"]
    assert meta["base_rate"] == 200.0
    assert meta["input_basis"] == "nutrient" and meta["nutrient_base_rate_kg_ha"] == 92.0


def test_product_basis_keeps_the_stated_product_rate():
    out = _run(rate_basis="product", base_rate=150, product_ref="MAP 11-52-0")
    z = out["prescription_zones"][0]
    assert z["rate"] == 150.0 and z["rate_basis"] == "product"
    assert z["product_ref"] == "MAP 11-52-0" and z["nutrient_rate_kg_ha"] is None
    graded = _run(
        rate_basis="product",
        base_rate=150,
        product_ref="MAP",
        nutrient="P2O5",
        product_grade_pct=52,
    )
    assert graded["prescription_zones"][0]["nutrient_rate_kg_ha"] == 78.0


def test_lime_keeps_its_unit_path_without_a_fertilizer_basis():
    ph = {
        "result_id": "r-ph",
        "quality_status": "approved",
        "analyte": "ph",
        "value": 5.4,
        "unit": "1",
        "sampled_on": (date.today() - timedelta(days=30)).isoformat(),
        "depth_cm_from": 0,
        "depth_cm_to": 20,
    }
    lab = {"approved_soil_lab": {"owner": "sahool-platform", "field_id": "f1", "results": [ph]}}
    out = _run(product_type="lime", base_rate=2, evidence_context=lab)
    assert out["vra_prescription"]["unit"] == "t_ha"
    assert "rate_basis" not in out["prescription_zones"][0]


def test_isoxml_preview_writes_ddi_0006_in_mg_per_m2():
    res = _run(rate_basis="product", base_rate=120, product_ref="urea")
    xml = E.build_prescription_export(res, "isoxml")["payload"]
    assert '<PDV A="0006" B="12000" C="mg/m2"/>' in xml  # 120 kg/ha
    assert 'C="kg_ha"' not in xml
    seed = {
        "vra_prescription": {"prescription_id": "s"},
        "prescription_zones": [{"zone_id": "z", "rate": 30, "unit": "seeds_m2"}],
    }
    out = E.build_prescription_export(seed, "isoxml")
    assert "PDV" not in out["payload"] and "seeds_m2" in out["note"]
