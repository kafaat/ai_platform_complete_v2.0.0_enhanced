"""F-SN-01 — an approved lab result supports a VRA product only if it is evidence *for it*.

Before this fix ``generate_vra_prescription`` treated any approved owner result with a
finite value for any known analyte as lab support for every product: an approved clay-%
result collected on 2010-01-01 made every zone ``lab_supported`` for fertilizer *and*
lime, lifted the low-zone estimate cap (1.08 → 1.16) and removed the need for
estimation consent. Olsen-P, total-P digestion and total-N combustion gave identical
rates and support.

Lab support is now action-specific: the record must carry an analyte relevant to the
product, in its canonical unit, by a method the platform's thresholds are calibrated on
(Olsen for P), from a sample with a declared depth interval, collected no longer ago
than the shared current-advice policy (``shared.soil_sampling_guidance``). Ineligible
approved results stay visible in ``laboratory_basis.not_eligible`` with their reason.

Pure functions over the platform's own block builder (``lab_store.approved_soil_lab_block``).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

# Fertilizer VRA needs an explicit rate basis (no default rate); a product basis
# keeps the historical 120 kg/ha base these tests compare against.
_FERT_BASIS = {"rate_basis": "product", "base_rate": 120, "product_ref": "urea 46-0-0"}


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist.vra_prescription_engine import generate_vra_prescription  # noqa: E402


def _load_lab_store():
    path = ROOT / "services" / "sahool-platform" / "api" / "lab_store.py"
    spec = importlib.util.spec_from_file_location("sn01_platform_lab_store", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LAB_STORE = _load_lab_store()
_FIELD, _TENANT = "field-sn01", "00000000-0000-0000-0000-00000000000a"
_ZONES = [
    {"zone_id": "z-high", "productivity_class": "high", "area_ha": 1.0},
    {"zone_id": "z-low", "productivity_class": "low", "area_ha": 1.0},
]
_RECENT = date.today() - timedelta(days=30)
_OLD = date(2010, 1, 1)


def _row(analyte, value, unit, method, sampled_on=_RECENT, **over):
    row = {
        "sample_id": "s-1",
        "sampled_on": sampled_on,
        "zone_id": None,
        "depth_cm_from": 0,
        "depth_cm_to": 20,
        "analyte": analyte,
        "result_id": f"r-{analyte}-{method}",
        "unit": unit,
        "value_json": json.dumps(value),  # asyncpg returns JSONB as text
        "method_code": method,
        "quality_status": "approved",
        "approved_at": datetime.now(UTC) - timedelta(days=20),
    }
    row.update(over)
    return row


def _clay(**over):
    return _row("clay_pct", 25, "%", "hydrometer", **over)


def _olsen(**over):
    return _row("phosphorus_mg_kg", 12, "mg/kg", "olsen", **over)


def _ph(**over):
    return _row("ph", 5.4, "1", "water_1_2_5", **over)


def _ctx(*rows):
    return {
        "tenant_id": _TENANT,
        "approved_soil_lab": LAB_STORE.approved_soil_lab_block(_FIELD, _TENANT, list(rows)),
    }


def _vra(product, *rows, **params):
    return generate_vra_prescription(
        {
            "zones": [dict(z) for z in _ZONES],
            "product_type": product,
            **(_FERT_BASIS if product == "fertilizer" else {}),
            **params,
        },
        field_id=_FIELD,
        evidence_context=_ctx(*rows) if rows else None,
    )


def _levels(out):
    return {z["zone_id"]: z["evidence_level"] for z in out["prescription_zones"]}


def _not_eligible(out):
    basis = out["vra_prescription"]["laboratory_basis"]
    return {r["result_id"]: r["reason"] for r in basis.get("not_eligible", [])}


# ── the audit reproduction: an old clay result is not fertilizer or lime evidence ──
@pytest.mark.parametrize("product", ["fertilizer", "lime"])
def test_old_clay_result_grants_no_lab_support_and_keeps_the_estimate_cap(product):
    strict = _vra(product, _clay(sampled_on=_OLD))
    assert strict["vra_prescription"] is None, (
        "an irrelevant 2010 clay result must not replace estimation consent: "
        f"{strict['readiness_gate']}"
    )
    assert strict["readiness_gate"]["reason"] == "missing_lab_results_or_estimation_consent"

    estimated = _vra(product, allow_estimated=True)
    out = _vra(product, _clay(sampled_on=_OLD), allow_estimated=True)
    assert "lab_supported" not in set(_levels(out).values()), _levels(out)
    assert [z["rate"] for z in out["prescription_zones"]] == [
        z["rate"] for z in estimated["prescription_zones"]
    ], "the low-zone estimate cap must stay without product-relevant lab evidence"
    assert out["vra_prescription"]["confidence"] == estimated["vra_prescription"]["confidence"]
    assert out["data_completeness"]["lab_results"] is False
    assert out["vra_prescription"]["laboratory_basis"]["results"] == []
    assert _not_eligible(out) == {"r-clay_pct-hydrometer": "analyte_not_relevant_to_product"}
    assert out["ready_for_machine_export"] is False


@pytest.mark.parametrize("product", ["fertilizer", "lime"])
def test_recent_clay_result_is_still_not_evidence_for_fertilizer_or_lime(product):
    out = _vra(product, _clay(), allow_estimated=True)
    assert "lab_supported" not in set(_levels(out).values()), _levels(out)
    assert _not_eligible(out) == {"r-clay_pct-hydrometer": "analyte_not_relevant_to_product"}


@pytest.mark.parametrize(
    "row, reason",
    [
        (_row("phosphorus_mg_kg", 500, "mg/kg", "total_p_digest"), "method_not_calibrated"),
        (_row("phosphorus_mg_kg", 30, "mg/kg", "bray_1"), "method_not_calibrated"),
        (_row("phosphorus_mg_kg", 12, "mg/kg", None), "method_not_calibrated"),
        (
            _row("nitrogen_mg_kg", 2000, "mg/kg", "total_n_combustion"),
            "analyte_not_relevant_to_product",
        ),
        (_row("phosphorus_mg_kg", 12, "%", "olsen"), "unit_not_comparable"),
        (_olsen(sampled_on=_OLD), "sample_older_than_current_advice_policy"),
        (_olsen(sampled_on=None), "sample_collection_date_unknown"),
        (
            _olsen(sampled_on=date.today() + timedelta(days=5)),
            "sample_dated_in_future",
        ),
        (_olsen(depth_cm_from=None, depth_cm_to=None), "sample_depth_unknown"),
    ],
)
def test_fertilizer_support_needs_olsen_p_mg_kg_recent_and_depth_declared(row, reason):
    estimated = _vra("fertilizer", allow_estimated=True)
    out = _vra("fertilizer", row, allow_estimated=True)
    assert "lab_supported" not in set(_levels(out).values()), (reason, _levels(out))
    assert [z["rate"] for z in out["prescription_zones"]] == [
        z["rate"] for z in estimated["prescription_zones"]
    ]
    assert list(_not_eligible(out).values()) == [reason]


def test_olsen_total_p_and_total_n_no_longer_give_identical_support():
    outs = [
        _vra("fertilizer", r, allow_estimated=True)
        for r in (
            _olsen(),
            _row("phosphorus_mg_kg", 500, "mg/kg", "total_p_digest"),
            _row("nitrogen_mg_kg", 2000, "mg/kg", "total_n_combustion"),
        )
    ]
    levels = [set(_levels(o).values()) for o in outs]
    assert levels[0] == {"lab_supported"}
    assert "lab_supported" not in levels[1] | levels[2]
    assert outs[0]["prescription_zones"][1]["rate"] > outs[1]["prescription_zones"][1]["rate"]


# ── positive controls: suitable, recent, matching evidence is still lab support ──
def test_recent_olsen_p_with_depth_supports_fertilizer_and_lifts_the_cap():
    estimated = _vra("fertilizer", allow_estimated=True)
    out = _vra("fertilizer", _olsen())
    assert set(_levels(out).values()) == {"lab_supported"}, _levels(out)
    assert out["readiness_gate"]["reason"] == "lab_supported"
    assert out["prescription_zones"][1]["rate"] == round(120.0 * 1.16, 2)
    assert out["prescription_zones"][1]["rate"] > estimated["prescription_zones"][1]["rate"]
    (used,) = out["vra_prescription"]["laboratory_basis"]["results"]
    assert used["method_code"] == "olsen" and used["sampled_on"] == _RECENT.isoformat()
    assert (used["depth_cm_from"], used["depth_cm_to"]) == (0, 20)
    assert out["ready_for_machine_export"] is False


def test_recent_ph_supports_lime_but_not_fertilizer_and_olsen_p_not_lime():
    lime = _vra("lime", _ph(), _olsen())
    assert set(_levels(lime).values()) == {"lab_supported"}
    assert [r["analyte"] for r in lime["vra_prescription"]["laboratory_basis"]["results"]] == ["ph"]
    assert _not_eligible(lime) == {"r-phosphorus_mg_kg-olsen": "analyte_not_relevant_to_product"}

    fert = _vra("fertilizer", _ph(), allow_estimated=True)
    assert "lab_supported" not in set(_levels(fert).values())


def test_zone_bound_eligible_result_still_supports_only_its_zone():
    out = _vra("fertilizer", _olsen(zone_id="z-low"), allow_estimated=True)
    assert _levels(out) == {
        "z-high": "estimated_requires_agronomist_review",
        "z-low": "lab_supported",
    }


def test_owner_block_carries_the_sample_depth_interval():
    block = LAB_STORE.approved_soil_lab_block(_FIELD, _TENANT, [_olsen()])
    (record,) = block["results"]
    assert (record["depth_cm_from"], record["depth_cm_to"]) == (0.0, 20.0)


def test_sample_currency_policy_mirrors_the_canonical_nutrient_ledger():
    import inspect

    from shared.soil_sampling_guidance import SOIL_LAB_CURRENT_ADVICE_MAX_AGE_DAYS

    path = ROOT / "services" / "sahool-platform" / "api" / "canonical_nutrient_ledger.py"
    spec = importlib.util.spec_from_file_location("sn01_canonical_nutrient_ledger", path)
    ledger = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ledger  # dataclasses resolve the module by name
    spec.loader.exec_module(ledger)
    default = (
        inspect.signature(ledger.build_canonical_nutrient_ledger)
        .parameters["max_soil_age_days"]
        .default
    )
    assert SOIL_LAB_CURRENT_ADVICE_MAX_AGE_DAYS == default == ledger.SOIL_SUPPLY_TTL_DAYS["P"]
