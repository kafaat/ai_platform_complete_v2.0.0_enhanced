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
_FERT_BASIS = {
    "rate_basis": "product",
    "base_rate": 120,
    "product_ref": "TSP 0-46-0",
    "nutrient": "P2O5",
    "product_grade_pct": 46,
}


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
    return _row("phosphorus_mg_kg", 8, "mg/kg", "olsen", **over)


def _ph(**over):
    return _row("ph", 5.4, over.pop("unit", "1"), "water_1_2_5", **over)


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
def test_old_clay_result_grants_no_lab_support_and_keeps_the_estimate_cap():
    product = "fertilizer"  # lime without a pH result is blocked: see the lime tests below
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


def test_recent_clay_result_is_still_not_evidence_for_fertilizer_or_lime():
    out = _vra("fertilizer", _clay(), allow_estimated=True)
    assert "lab_supported" not in set(_levels(out).values()), _levels(out)
    expected = {"r-clay_pct-hydrometer": "analyte_not_relevant_to_product"}
    assert _not_eligible(out) == expected
    lime = _vra("lime", _clay(), base_rate=2, allow_estimated=True)
    assert lime["vra_prescription"] is None
    assert lime["readiness_gate"]["reason"] == "missing_acid_soil_ph_result"
    assert lime["readiness_gate"]["lab_results_not_eligible"] == expected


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
    lime = _vra("lime", _ph(), _olsen(), base_rate=2)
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


# ── VRA-LAB-VALUE-NOT-READ-01: the value is read, not only its presence ─────────────
_UREA = {"product_ref": "urea 46-0-0", "nutrient": "N"}
_LOW_IS_LAST = [
    *_ZONES[:1],
    {"zone_id": "z-mid", "productivity_class": "medium", "area_ha": 1.0},
    *_ZONES[1:],
]


def _p(value, **over):
    return _olsen(value_json=json.dumps(value), **over)


def _reason(out):
    return out["readiness_gate"]["reason"]


def _rates(out):
    return [z["rate"] for z in out["prescription_zones"]]


def test_raising_olsen_p_never_raises_a_rate_or_the_confidence():
    values = [0, 2, 5, 9.99, 10, 10.01, 12, 30, 80, 5000]
    baseline = _vra("fertilizer", zones=_LOW_IS_LAST, allow_estimated=True)
    # The value moves on the whole field, then on one zone while the others stay deficient.
    for rows in (
        lambda v: [_p(v)],
        lambda v: [
            _p(4, zone_id="z-high", result_id="h"),
            _p(4, zone_id="z-mid", result_id="m"),
            _p(v, zone_id="z-low", result_id="l"),
        ],
    ):
        previous = None
        for value in values:
            out = _vra("fertilizer", *rows(value), zones=_LOW_IS_LAST, allow_estimated=True)
            now = (*_rates(out), out["vra_prescription"]["confidence"])
            if previous is not None:
                assert all(a <= b for a, b in zip(now, previous, strict=True)), (value, now)
            previous = now
            if value >= 10:
                assert (
                    out["prescription_zones"][2]["rate"]
                    <= baseline["prescription_zones"][2]["rate"]
                ), f"Olsen-P {value} gave the low zone more than no analysis at all"


@pytest.mark.parametrize("value", [10, 12, 80, 5000])
def test_olsen_p_that_is_not_deficient_supports_nothing(value):
    strict = _vra("fertilizer", _p(value))
    assert strict["vra_prescription"] is None
    assert _reason(strict) == "phosphorus_analysis_shows_no_deficiency"
    assert "الفوسفور غير ناقص" in strict["readiness_gate"]["message_ar"]

    estimated = _vra("fertilizer", allow_estimated=True)
    out = _vra("fertilizer", _p(value), allow_estimated=True)
    assert _rates(out) == _rates(estimated)
    assert out["vra_prescription"]["confidence"] == estimated["vra_prescription"]["confidence"]
    assert set(_levels(out).values()) == {"estimated_requires_agronomist_review"}
    assert set(_not_eligible(out).values()) == {"phosphorus_not_deficient"}
    assert "الفوسفور غير ناقص" in out["warnings"][0] and f"= {value} " in out["warnings"][0]
    assert not any("غير مرفقة" in w for w in out["warnings"]), "the analysis is attached"


def test_a_zone_that_is_not_deficient_needs_consent_even_beside_a_deficient_one():
    rows = [_p(80, zone_id="z-high", result_id="a"), _p(4, zone_id="z-low", result_id="b")]
    assert _reason(_vra("fertilizer", *rows)) == "phosphorus_analysis_shows_no_deficiency"
    out = _vra("fertilizer", *rows, allow_estimated=True)
    assert _levels(out) == {
        "z-high": "estimated_requires_agronomist_review",
        "z-low": "lab_supported",
    }
    assert "(z-high)" in out["warnings"][0]


def test_conflicting_olsen_results_in_a_zone_give_no_support():
    rows = [_p(80, result_id="field"), _p(4, zone_id="z-low", result_id="zone")]
    out = _vra("fertilizer", *rows, allow_estimated=True)
    assert "lab_supported" not in set(_levels(out).values())
    assert _not_eligible(out) == {
        "field": "phosphorus_not_deficient",
        "zone": "overruled_by_conflicting_result",
    }


@pytest.mark.parametrize("nutrient", ["N", "K2O", None])
def test_olsen_p_supports_only_a_dose_declared_as_p2o5(nutrient):
    declared = {**_UREA, "nutrient": nutrient}
    assert _reason(_vra("fertilizer", _p(4), **declared)) == (
        "missing_lab_results_or_estimation_consent"
    )
    out = _vra("fertilizer", _p(4), **declared, allow_estimated=True)
    assert _rates(out) == _rates(_vra("fertilizer", **declared, allow_estimated=True))
    assert "lab_supported" not in set(_levels(out).values())
    assert set(_not_eligible(out).values()) == {"declared_nutrient_is_not_p2o5"}


def _raw_ctx(**record):
    base = {
        "result_id": "r-raw",
        "quality_status": "approved",
        "sampled_on": _RECENT.isoformat(),
        "depth_cm_from": 0,
        "depth_cm_to": 20,
    }
    return {
        "approved_soil_lab": {"owner": "sahool-platform", "results": [{**base, **record}]},
    }


@pytest.mark.parametrize("value", [-5, -0.01, float("nan"), float("inf"), "n/a", True])
def test_an_impossible_phosphorus_value_is_never_evidence(value):
    record = {"analyte": "phosphorus_mg_kg", "unit": "mg/kg", "method_code": "olsen"}
    out = generate_vra_prescription(
        {**_FERT_BASIS, "zones": _ZONES, "allow_estimated": True},
        field_id=_FIELD,
        evidence_context=_raw_ctx(value=value, **record),
    )
    assert "lab_supported" not in set(_levels(out).values())
    assert _not_eligible(out) == {"r-raw": "impossible_value"}
    json.dumps(out, allow_nan=False)  # the refused value must not break the response


@pytest.mark.parametrize("value", [-1, 0, 14.1, float("nan"), True])
def test_an_impossible_ph_is_never_evidence_for_lime(value):
    out = generate_vra_prescription(
        {"product_type": "lime", "base_rate": 2, "zones": _ZONES, "allow_estimated": True},
        field_id=_FIELD,
        evidence_context=_raw_ctx(analyte="ph", unit="1", value=value),
    )
    assert _reason(out) == "missing_acid_soil_ph_result"
    assert out["readiness_gate"]["lab_results_not_eligible"] == {"r-raw": "impossible_value"}


# ── lime: only on a soil shown to be acid ───────────────────────────────────────────
@pytest.mark.parametrize("consent", [False, True])
@pytest.mark.parametrize(
    "rows, reason",
    [
        ([], "missing_acid_soil_ph_result"),
        ([_ph(value_json="7")], "soil_ph_not_acid"),
        ([_ph(value_json="8.5")], "soil_ph_not_acid"),
        # A pH >= 7 forbids lime whatever its age, depth or unit; an acid one must be eligible.
        ([_ph(value_json="8.5", sampled_on=_OLD)], "soil_ph_not_acid"),
        ([_ph(value_json="8.5", depth_cm_from=None, unit=None)], "soil_ph_not_acid"),
        ([_ph(sampled_on=_OLD)], "missing_acid_soil_ph_result"),
        # Conflicting results in the same soil: the one against lime wins.
        ([_ph(result_id="a"), _ph(value_json="7.8", result_id="b")], "soil_ph_not_acid"),
        (
            [_ph(result_id="a", zone_id="z-low"), _ph(value_json="7.8", result_id="b")],
            "soil_ph_not_acid",
        ),
    ],
)
def test_lime_is_blocked_without_a_result_showing_acid_soil(rows, reason, consent):
    out = _vra("lime", *rows, base_rate=2, allow_estimated=consent)
    assert out["vra_prescription"] is None and out["prescription_zones"] == []
    assert _reason(out) == reason
    assert out["readiness_gate"]["message_ar"]


@pytest.mark.parametrize(
    "mid, reason", [("8.2", "soil_ph_not_acid"), (None, "missing_acid_soil_ph_result")]
)
def test_lime_needs_an_acid_ph_in_every_zone(mid, reason):
    rows = [_ph(result_id=z, zone_id=z) for z in ("z-high", "z-low")]
    if mid:
        rows.append(_ph(result_id="mid", zone_id="z-mid", value_json=mid))
    out = _vra("lime", *rows, zones=_LOW_IS_LAST, base_rate=3, allow_estimated=True)
    assert out["prescription_zones"] == [] and _reason(out) == reason
    assert out["readiness_gate"]["zones_without_acid_ph"] == ["z-mid"]
    assert "المناطق: z-mid." in _message(out)

    out = _vra("lime", *rows, zones=_ZONES, base_rate=3)  # the acid zones, high and low
    assert _rates(out) == [3, 3], "a productivity class says nothing about the lime needed"
    assert any("قرار مهندس زراعي" in w for w in out["warnings"])


# ── results must be matched to the right zone, and none may be missing ──────────────
_LIME = {"base_rate": 1}


@pytest.mark.parametrize("requested", ["z-low", "z-low ", " z-low "])
def test_a_padded_zone_id_does_not_hide_the_result_against_the_dose(requested):
    zones = [_ZONES[0], {**_ZONES[1], "zone_id": requested}]
    against = {"zone_id": "z-low", "result_id": "zone"}
    out = _vra("lime", _ph(), _ph(value_json="8.5", **against), zones=zones, **_LIME)
    assert _reason(out) == "soil_ph_not_acid"
    out = _vra("fertilizer", _p(5), _p(18, **against), zones=zones, allow_estimated=True)
    assert _rates(out) == [120, 120]


@pytest.mark.parametrize("zone_id", ["", " ", None, " z-high ", True, 1.5, ["z"]])
def test_zones_that_cannot_be_told_apart_are_blocked(zone_id):
    zones = [_ZONES[0], {**_ZONES[1], "zone_id": zone_id}]
    for out in (
        _vra("lime", _ph(), zones=zones, **_LIME),
        _vra("fertilizer", _p(5), zones=zones, allow_estimated=True),
    ):
        assert out["prescription_zones"] == [] and _reason(out) == "ambiguous_zone_identity"


def test_unnamed_zones_take_field_results_but_never_a_named_zones_result():
    unnamed = [{"productivity_class": "low", "area_ha": 1.0}]
    assert _rates(_vra("lime", _ph(), zones=unnamed, **_LIME)) == [1]
    # The engine's own fallback id must not pick up a result of a real zone with that name.
    out = _vra("lime", _ph(zone_id="zone-1"), zones=unnamed, **_LIME)
    assert _reason(out) == "ambiguous_zone_identity"


def test_more_zones_than_one_prescription_covers_are_blocked_not_dropped():
    zones = [{**_ZONES[0], "zone_id": f"z-{i}"} for i in range(13)]
    assert _reason(_vra("lime", _ph(), zones=zones, **_LIME)) == "more_zones_than_supported"
    assert len(_vra("lime", _ph(), zones=zones[:12], **_LIME)["prescription_zones"]) == 12


@pytest.mark.parametrize("zone_id", ["", " "])
def test_a_blank_lab_zone_does_not_make_the_result_field_wide(zone_id):
    out = _vra("lime", _ph(zone_id=zone_id), **_LIME)
    assert _reason(out) == "missing_acid_soil_ph_result"
    out = _vra("fertilizer", _p(5, zone_id=zone_id), allow_estimated=True)
    assert _rates(out) == [120, 120]
    assert set(_not_eligible(out).values()) == {"invalid_lab_zone"}


def test_results_dropped_by_the_context_budget_leave_no_lab_support():
    ctx = _ctx(_ph(), _p(5))
    ctx["approved_soil_lab"]["results_omitted_by_budget"] = 2
    common = {"zones": _ZONES, "allow_estimated": True}
    lime = generate_vra_prescription(
        {"product_type": "lime", **_LIME, **common}, field_id=_FIELD, evidence_context=ctx
    )
    assert _reason(lime) == "lab_results_incomplete"
    fert = generate_vra_prescription(
        {**_FERT_BASIS, **common}, field_id=_FIELD, evidence_context=ctx
    )
    assert _rates(fert) == [120, 120]
    assert _not_eligible(fert)["r-phosphorus_mg_kg-olsen"] == "lab_results_incomplete"


@pytest.mark.parametrize(
    "product_ref, supported",
    [
        ("0-46-0", True),
        ("سوبر فوسفات ثلاثي 0-46-0", True),
        ("urea 46-0-0", False),
        ("DAP 18-46-0", False),
        ("NPK 20-20-20", False),
        ("0-46-0 + 46-0-0", False),
        ("DAP", False),
        ("0-46-0-12", False),
        ("TSP 0–46–0", True),
        ("سوبر فوسفات ثلاثي ٠-٤٦-٠", True),
        ("TSP 0 - 46 - 0", True),
        ("TSP 0-46-0 50-100 kg/ha", True),
        ("TSP 0-46-0 25-50 kg", True),
        ("TSP 0-46-0 15-15-15%", False),
        ("TSP 0-46-0 10-12%", False),
        ("TSP 0-46-0 50-100", False),
        ("TSP 0-46-0 5-11-24", False),
    ],
)
def test_olsen_p_supports_a_named_product_only_when_its_grade_is_phosphorus_alone(
    product_ref, supported
):
    out = _vra("fertilizer", _p(5), product_ref=product_ref, allow_estimated=True)
    assert _rates(out) == ([120, 139.2] if supported else [120, 120])
    if not supported:
        assert set(_not_eligible(out).values()) == {"product_is_not_phosphorus_only"}


@pytest.mark.parametrize("consent", ["false", "true", 1])
def test_estimation_consent_is_only_a_true_boolean(consent):
    assert _reason(_vra("fertilizer", allow_estimated=consent)) == (
        "missing_lab_results_or_estimation_consent"
    )


def test_support_for_one_zone_does_not_replace_consent_for_the_others():
    out = _vra("fertilizer", _p(5, zone_id="z-low"))
    assert _reason(out) == "missing_lab_results_or_estimation_consent"
    assert "z-high" in _message(out)
    assert out["readiness_gate"]["zones_without_lab_support"] == ["z-high"]


def _message(out):
    return out["readiness_gate"].get("message_ar", "")


def test_numeric_zone_ids_are_read_as_their_text():
    zones = [{**_ZONES[0], "zone_id": 1}, {**_ZONES[1], "zone_id": 2.0}]
    out = _vra("fertilizer", _p(5), zones=zones)
    assert list(_levels(out)) == ["1", "2"] and _rates(out) == [120, 139.2]
    out = _vra("fertilizer", _p(5), _p(80, zone_id="2", result_id="z"), zones=zones)
    assert _reason(out) == "phosphorus_analysis_shows_no_deficiency"
    zones[1]["zone_id"] = "1"
    assert _reason(_vra("fertilizer", _p(5), zones=zones)) == "ambiguous_zone_identity"


# ── a sufficient soil is reported whatever the product details are ──────────────────
@pytest.mark.parametrize(
    "product",
    [
        {"product_ref": "DAP 18-46-0"},
        {"product_ref": "DAP 18-46-0", "nutrient": "N"},
        {"product_ref": "DAP 18-46-0", "nutrient": None},
        {"product_ref": "TSP"},
        {"product_ref": "TSP 0-46-0", "product_grade_pct": None},
        {"product_ref": "سوبر فوسفات ثلاثي", "nutrient": None},
        {"rate_basis": "nutrient", "base_rate": None, "nutrient_rate": 60, "product_ref": None},
    ],
)
def test_sufficient_phosphorus_is_said_before_any_product_detail(product):
    blocked = _vra("fertilizer", _p(80), **product)
    assert _reason(blocked) == "phosphorus_analysis_shows_no_deficiency"
    assert "الفوسفور غير ناقص" in _message(blocked) and "Olsen-P = 80" in _message(blocked)
    out = _vra("fertilizer", _p(80), **product, allow_estimated=True)
    assert "الفوسفور غير ناقص" in out["warnings"][0] and "Olsen-P = 80" in out["warnings"][0]
    assert set(_not_eligible(out).values()) == {"phosphorus_not_deficient"}
    assert "lab_supported" not in set(_levels(out).values())


@pytest.mark.parametrize(
    "name",
    [
        "Urea 46-0-0",
        "سوبر يوريا",
        "phosphorus-free 20% N",
        "سماد خالٍ من الفوسفور",
        "Urea batch 2024-11",
        "Urea 2024-11",
        "يوريا دفعة 24-11",
        "Urea 2-4 mm",
        "Urea 50-100 kg/ha",
        "Urea 25-50 kg",
        "يوريا ٥٠-١٠٠ كجم/هكتار",
        "Urea 50-100 كغ",
        "Urea 2.5–5.5kg",
        "Urea batch 5-11-24",
        "Urea lot 15-15-15",
        "Phosphogypsum",
    ],
)
def test_a_fertilizer_without_phosphorus_is_not_judged_by_the_phosphorus_result(name):
    product = {**_UREA, "product_ref": name}
    strict = _vra("fertilizer", _p(80), **product)
    assert _reason(strict) == "missing_lab_results_or_estimation_consent"
    assert "غير ناقص" not in _message(strict)
    out = _vra("fertilizer", _p(80), **product, allow_estimated=True)
    assert set(_not_eligible(out).values()) == {"declared_nutrient_is_not_p2o5"}
    assert not any("غير ناقص" in w for w in out["warnings"])


@pytest.mark.parametrize(
    "name",
    [
        "15-15-15%",
        "15-15-15% 50-100 kg/ha",
        "15-15-15 10-12%",
        # A two-part nitrogen-phosphorus grade is not a percentage or weight range.
        "سماد 18-46%",
        "Compound 20-20 %",
        "NP 18-46 kg",
        "NP fertilizer 18-46 kg",
        "N-P 18-46 kg",
        "N P 18-46 kg",
        "N:P 18-46 kg",
        "NP+S 20-20 kg",
        "سماد مركب 18-46 كغ",
        "Compound 11-52 kg",
        "سماد 18-46 50 kg",
        "سماد 18-46 25-50 kg",
    ],
)
def test_a_complete_grade_keeps_its_phosphorus_even_next_to_a_quantity(name):
    out = _vra("fertilizer", _p(80), product_ref=name, nutrient="N")
    assert _reason(out) == "phosphorus_analysis_shows_no_deficiency"


@pytest.mark.parametrize("name", ["TSP 50-100 kg/ha", "TSP 10-12%", "TSP 0-46-0 15-15-15%"])
def test_quantities_cannot_establish_a_phosphorus_only_grade(name):
    out = _vra("fertilizer", _p(5), product_ref=name)
    assert out["vra_prescription"] is None
    assert "lab_supported" not in set(_levels(out).values())


@pytest.mark.parametrize(
    "product, said, not_said",
    [
        ({"product_ref": "TSP"}, ["تركيبة السماد"], ["العنصر المعلن", "نسبة P2O5"]),
        ({"nutrient": None}, ["العنصر المعلن"], ["تركيبة السماد", "نسبة P2O5"]),
        ({"product_grade_pct": None}, ["نسبة P2O5"], ["العنصر المعلن", "تركيبة السماد"]),
        (
            {"product_ref": "سوبر فوسفات", "nutrient": None, "product_grade_pct": None},
            ["العنصر المعلن", "تركيبة السماد", "نسبة P2O5"],
            [],
        ),
        ({"product_ref": "0-18-0"}, ["46٪ لا تطابق", "0-18-0"], ["اذكر:"]),
        (
            {"rate_basis": "nutrient", "base_rate": None, "nutrient_rate": 60, "product_ref": None},
            ["اسم السماد"],
            ["العنصر المعلن"],
        ),
    ],
)
def test_a_deficient_soil_with_an_incomplete_product_says_what_to_state(product, said, not_said):
    blocked = _vra("fertilizer", _p(5), **product)
    assert _reason(blocked) == "phosphorus_product_details_required"
    assert all(part in _message(blocked) for part in said), _message(blocked)
    assert not any(part in _message(blocked) for part in not_said), _message(blocked)
    out = _vra("fertilizer", _p(5), **product, allow_estimated=True)
    assert "lab_supported" not in set(_levels(out).values())
    assert _rates(out)[0] == _rates(out)[1], "no uplift without lab support"
    assert any(all(part in w for part in said) for w in out["warnings"])


# ── a lime word in a name may refuse a request, never make it lime ──────────────────
_LIME_NAMES = [
    "جير زراعي CaCO3",
    "الجير المطفأ",
    "جِير حي",
    "كلس مطحون",
    "حجر جيري",
    "كربونات الكالسيوم",
    "دولوميت",
    "دولومايت",
    "CaCO₃",
    "calcium-carbonate",
    "Agricultural lime",
    "ag-lime",
    "AgLime",
    "Quicklime",
    "Hydrated Lime",
    "limestone powder",
    "Dolomitic",
    "Ca(OH)2",
    "CaO 90%",
    "جبس مع جير",
    "Lime25kg",
    "Garden lime soil amendment",
    "Lime Soil Conditioner",
    "كاربونات الكالسيوم",
    "أوكسيد الكالسيوم",
    "كالسيوم كربونات",
    "هيدروكسيد كالسيوم",
    "لايم",
    "لايم ستون",
    "CaMg(CO3)2",
    # what looks like a grade but is not one, or adds no nutrient
    "Dolomite 0-0-0",
    "جير زراعي 2024-11-05",
    "جير زراعي 03-11-24",
    "Agricultural lime batch 5-11-3",
    "Agricultural lime, nitrate-free",
    "جير خالٍ من النترات",
    "lime 10-20-40 mesh",
    "lime 5-10-15 t/ha",
    "Dolomite 30-20-0 %",
    "جير50كغ",
]
_NOT_LIME_NAMES = [
    "جبس زراعي",
    "Gypsum CaSO4",
    "جبس للتربة الكلسية",
    "gypsum for lime soils",
    "limestone ammonium nitrate 28-0-0",
    "calcium nitrate 26% CaO",
    "سوبر فوسفات للأراضي الجيرية",
    "geranium جيرانيوم",
    "NPK for lime trees",
    "lime-free compost",
    "sulphate of lime",
    "كبريتات الجير",
    "phosphate of lime",
    "limestone soil improver",
    "Persian lime seedlings",
    "شتلات لايم",
    "حمض كبريتيك لمعالجة الجير",
    "مذيب الكلس",
    "حديد للاصفرار الجيري",
    "iron chelate for lime-induced chlorosis",
]
# Fertilizers whose trade names carry a lime word, with the nutrient they are sold for.
_LIME_NAMED_FERTILIZERS = [
    ("نترات الجير 15.5-0-0", "N", 15.5),
    ("نيترات الجير", "N", 15.5),
    ("نترات النشادر الجيرية", "N", 31),
    ("نترات نشادر جيرية", "N", 31),
    ("نترات الأمونيوم الجيري", "N", 26),
    ("nitrate of lime 15.5-0-0", "N", 15.5),
    ("ammonium nitrate limestone 27-0-0", "N", 27),
    ("ammonium nitrate limestone", "N", 27),
    ("CAN 27-0-0 + dolomite", "N", 27),
    ("CAN ٢٧–٠–٠ مع دولوميت", "N", 27),
    ("سيانميد الجير", "N", 20),
    ("lime nitrogen", "N", 20),
    ("superphosphate of lime 0-18-0", "P2O5", 18),
    ("superphosphate of lime", "P2O5", 18),
    ("سوبر فوسفات الجير", "P2O5", 18),
]


def _as_fertilizer(name, *rows, **params):
    product = {"product_ref": name, "nutrient": None, "product_grade_pct": None}
    return _vra(
        "fertilizer", *rows, **{**product, "base_rate": 2000, "allow_estimated": True, **params}
    )


def _refused_as_lime(name, **params):
    """The request is refused by name whatever the pH and whether an estimate was asked."""
    for rows in ([], [_ph(value_json="5.5")], [_ph(value_json="8.5")]):
        for estimate in (False, True):
            out = _as_fertilizer(name, *rows, **{**params, "allow_estimated": estimate})
            assert _reason(out) == "lime_must_be_requested_as_lime"
            assert out["prescription_zones"] == [] and out["vra_prescription"] is None
            message = _message(out)
            assert "هل هو جير؟" in message and "بالطن/هكتار" in message
            assert "دون هذه الكلمة" in message


@pytest.mark.parametrize("name", _LIME_NAMES)
def test_a_product_named_as_lime_must_be_requested_as_lime(name):
    _refused_as_lime(name)
    # Requested as lime, the pH decides and the stated rate is t/ha as given.
    declared = {"product_ref": name, "base_rate": 2, "allow_estimated": True}
    assert _reason(_vra("lime", _ph(value_json="8.5"), **declared)) == "soil_ph_not_acid"
    out = _vra("lime", _ph(), **declared)
    assert _rates(out) == [2, 2] and out["vra_prescription"]["unit"] == "t_ha"
    assert set(_levels(out).values()) == {"lab_supported"}


@pytest.mark.parametrize(
    "name, rate",
    [
        ("Calcium boron 8% CaO", 5),
        ("كالسيوم مخلب CaO 12%", 20),
        ("calcium chloride CaO 36%", 50),
        ("iron chelate for high lime soil", 20),
        ("يوريا للأراضي ذات الكلس العالي", 100),
        ("سماد عضوي كلسي", 2000),
        ("فسفات الجير", 200),
    ],
)
def test_a_name_that_may_not_be_lime_is_refused_and_never_supported_as_lime(name, rate):
    _refused_as_lime(name, base_rate=rate)


@pytest.mark.parametrize("name", _NOT_LIME_NAMES)
def test_gypsum_and_names_that_only_mention_lime_are_not_lime(name):
    out = _as_fertilizer(name, _ph(value_json="8.5"))
    assert _rates(out)[0] == 2000 and out["vra_prescription"]["product_type"] == "fertilizer"


@pytest.mark.parametrize("ph", ["5.5", "8.5"])
@pytest.mark.parametrize("name, nutrient, grade", _LIME_NAMED_FERTILIZERS)
def test_a_fertilizer_sold_under_a_lime_name_is_not_lime(name, nutrient, grade, ph):
    params = {"nutrient": nutrient, "product_grade_pct": grade, "base_rate": 300}
    strict = _as_fertilizer(name, _ph(value_json=ph), **params, allow_estimated=False)
    assert _reason(strict) == "missing_lab_results_or_estimation_consent"
    out = _as_fertilizer(name, _ph(value_json=ph), **params)
    vra = out["vra_prescription"]
    assert vra["product_type"] == "fertilizer" and vra["unit"] == "kg_ha"
    assert _rates(out) == [300, 300] and "lab_supported" not in set(_levels(out).values())
    zone = out["prescription_zones"][0]
    assert (zone["nutrient"], zone["product_grade_pct"]) == (nutrient, grade)
    # Declared as lime, it goes through the lime gate like any other lime.
    declared = _vra("lime", _ph(value_json="8.5"), product_ref=name, base_rate=1)
    assert _reason(declared) == "soil_ph_not_acid"


def test_the_lime_word_is_also_read_from_product_name():
    _refused_as_lime("SKU-1", product_name="جير زراعي")


def test_the_grade_is_also_read_from_product_name():
    out = _vra("fertilizer", _p(5), product_ref="SKU-1", product_name="TSP 0-46-0")
    assert set(_levels(out).values()) == {"lab_supported"}
    out = _vra("fertilizer", _p(5), product_ref="TSP 0-46-0", product_name="DAP 18-46-0")
    assert (
        "product_is_not_phosphorus_only"
        in out["readiness_gate"]["lab_results_not_eligible"].values()
    )


@pytest.mark.parametrize("declared", ["limestone", "جير", "Dolomite", "seed", "irrigation"])
def test_no_declared_type_takes_lime_around_its_gate(declared):
    _refused_as_lime("جير زراعي", product_type=declared, unit="t_ha")
    _refused_as_lime("X", product_type="agricultural lime")


# ── every block says what to do ─────────────────────────────────────────────────────
def test_an_old_result_that_still_blocks_is_named_with_how_to_replace_it():
    old = _ph(value_json="8.1", sampled_on=_OLD, result_id="old")
    newer = _ph(result_id="new", depth_cm_to=30)
    message = _message(_vra("lime", newer, old, base_rate=1))
    for part in ("pH = 8.1", "2010-01-01", "water_1_2_5", "0–20 سم", "أعد القياس نفسه"):
        assert part in message, message
    undeclared = {**old, "method_code": None}
    message = _message(_vra("lime", newer, undeclared, base_rate=1))
    assert "الطريقة غير معلنة" in message and "قرار مهندس زراعي" in message
    assert "أعد القياس نفسه" not in message, "repeating it could not replace the old result"
    elsewhere = {**old, "zone_id": "z-other", "result_id": "far"}
    assert _rates(_vra("lime", _ph(), elsewhere, base_rate=1)) == [1, 1]
    current = _message(_vra("lime", _ph(value_json="8.1"), base_rate=1))
    assert "أعد القياس نفسه" not in current and "لا تلغيها" not in current


@pytest.mark.parametrize(
    "rows, cause",
    [
        ([], "لا نتيجة مختبر معتمدة"),
        ([_olsen(sampled_on=_OLD)], "العينة قديمة"),
        ([_olsen(depth_cm_from=None)], "عمق العينة غير معلن"),
        ([_olsen(method_code="bray_1")], "Olsen"),
    ],
)
def test_a_block_or_an_estimate_names_the_actual_cause(rows, cause):
    message = _message(_vra("fertilizer", *rows))
    assert cause in message and "z-high, z-low" in message
    warnings = _vra("fertilizer", *rows, allow_estimated=True)["warnings"]
    assert any(cause in w for w in warnings), warnings
    others = {"العينة قديمة", "عمق العينة غير معلن", "قيمة غير ممكنة"} - {cause}
    assert not any(o in w for o in others for w in [message, *warnings])


def test_a_result_of_another_zone_is_not_given_as_the_reason():
    far = _p(80, zone_id="z-other")
    assert "غير ناقص" not in _message(_vra("fertilizer", far))
    out = _vra("fertilizer", far, allow_estimated=True)
    assert out["warnings"] and not any("غير ناقص" in w for w in out["warnings"])
    assert "غير ناقص" not in out["vra_prescription"]["laboratory_basis"]["statement_ar"]


def test_no_message_shows_an_internal_name():
    rows = [_p(80), _clay(), _ph(), _olsen(depth_cm_from=None, result_id="d")]
    outs = [
        _vra("fertilizer", *rows),
        _vra("fertilizer", *rows, allow_estimated=True),
        _vra("fertilizer", allow_estimated=True),
        _vra("fertilizer", _p(5), product_ref="TSP"),
        _vra("lime", *rows, base_rate=1e300),
        _vra("fertilizer", *rows, product_ref="جير زراعي"),
    ]
    for out in outs:
        vra = out["vra_prescription"] or {}
        basis = vra.get("base_rate_basis", {}).get("statement_ar", "")
        for text in (_message(out), basis, *out.get("warnings", [])):
            assert "_" not in text.replace("water_1_2_5", ""), text
            assert "بموافقتك" not in text


@pytest.mark.parametrize(
    "dropped",
    [{"results_omitted_by_budget": 2}, {"reason": "too_many_soil_lab_results", "results": []}],
)
@pytest.mark.parametrize("product", ["lime", "fertilizer"])
def test_results_that_did_not_all_arrive_are_not_called_missing(dropped, product):
    ctx = _ctx(_ph(), _p(5))
    ctx["approved_soil_lab"].update(dropped)
    basis = _FERT_BASIS if product == "fertilizer" else {"product_type": "lime", "base_rate": 1}
    params = {**basis, "zones": _ZONES}
    out = generate_vra_prescription(params, field_id=_FIELD, evidence_context=ctx)
    assert _reason(out) == "lab_results_incomplete"
    assert "لم تصل كلها" in _message(out) and "لا نتيجة" not in _message(out)
    if product == "fertilizer":
        out = generate_vra_prescription(
            {**params, "allow_estimated": True}, field_id=_FIELD, evidence_context=ctx
        )
        assert _rates(out) == [120, 120]
        assert "لم تصل كلها" in out["warnings"][0]
        assert not any("لا نتيجة مختبر معتمدة" in w for w in out["warnings"])


def test_a_result_against_the_dose_stands_when_others_were_dropped():
    ctx = _ctx(_ph(value_json="8.5"), _p(80))
    ctx["approved_soil_lab"]["results_omitted_by_budget"] = 2
    for params, reason in (
        ({"product_type": "lime", "base_rate": 1}, "soil_ph_not_acid"),
        (_FERT_BASIS, "phosphorus_analysis_shows_no_deficiency"),
    ):
        out = generate_vra_prescription(
            {**params, "zones": _ZONES}, field_id=_FIELD, evidence_context=ctx
        )
        assert _reason(out) == reason


def test_the_reason_of_a_block_is_not_lost_among_the_other_analytes():
    from services.ai_agronomist.tool_governance import sanitize_tool_result

    zones = [
        {"zone_id": f"zone-{i}", "productivity_class": "low", "area_ha": 1.0} for i in range(8)
    ]
    rows = [
        {
            **_clay(zone_id=zone["zone_id"], result_id=f"{zone['zone_id']}-{analyte}"),
            "analyte": analyte,
        }
        for zone in zones
        for analyte in ("clay_pct", "sand_pct", "ec_dsm", "potassium_mg_kg", "silt_pct")
    ]
    out = _vra("fertilizer", _p(80), *rows, zones=zones)
    gate = out["readiness_gate"]
    assert set(gate["lab_results_not_eligible"].values()) == {"phosphorus_not_deficient"}
    assert gate["other_analytes_not_listed"] == len(rows)
    assert "phosphorus_analysis_shows_no_deficiency" in str(sanitize_tool_result({"data": out}))


def test_an_impossible_value_takes_the_support_from_its_own_zone():
    out = _vra("fertilizer", _p(5), _p(-1, zone_id="z-low", result_id="x"), allow_estimated=True)
    assert _rates(out) == [120, 120]
    assert _levels(out) == {
        "z-high": "lab_supported",
        "z-low": "estimated_requires_agronomist_review",
    }
    out = _vra("lime", _ph(), _ph(value_json="75", zone_id="z-low", result_id="x"), base_rate=1)
    assert _reason(out) == "missing_acid_soil_ph_result"
    assert out["readiness_gate"]["zones_without_acid_ph"] == ["z-low"]


@pytest.mark.parametrize(
    "product, rows, limit",
    [
        ("fertilizer", [_p(5)], 100_000),
        ("lime", [_ph()], 100),
        ("seed", [], 10_000),
        ("irrigation", [], 1000),
    ],
)
def test_an_impossible_base_rate_is_refused_as_an_input_error(product, rows, limit):
    for rate in (1e300, limit * 1.01, 0.001):
        out = _vra(product, *rows, base_rate=rate, allow_estimated=True)
        assert out["prescription_zones"] == [] and _reason(out) == "base_rate_outside_input_check"
        assert "ليس توصية زراعية" in _message(out)
    assert _rates(_vra(product, *rows, base_rate=limit, allow_estimated=True))[0] == limit


def test_a_seed_rate_per_hectare_is_refused_and_the_unit_is_said():
    out = _vra("seed", base_rate=60_000, allow_estimated=True)
    assert _reason(out) == "base_rate_outside_input_check"
    assert "لكل متر مربع، لا لكل هكتار" in _message(out)


def test_an_unreadable_lab_block_is_not_reported_as_no_result():
    ctx = _ctx()
    ctx["approved_soil_lab"]["reason"] = "approved_soil_lab_read_failed"
    for params in (_FERT_BASIS, {"product_type": "lime", "base_rate": 1}):
        out = generate_vra_prescription(
            {**params, "zones": _ZONES}, field_id=_FIELD, evidence_context=ctx
        )
        assert _reason(out) == "lab_results_unreadable"
        assert "تعذّرت قراءة" in _message(out) and "لا نتيجة" not in _message(out)


@pytest.mark.parametrize(
    "params, reason, said",
    [
        ({"zones": []}, "missing_productivity_zones", "مناطق"),
        ({"zones": [{"zone_id": "a"}]}, "unclassified_productivity_zones", "فئة"),
        ({"product_grade_pct": 150}, "invalid_product_grade_pct", "100٪"),
        ({"nutrient_rate": 60}, "conflicting_rate_basis", "معدلان"),
        ({"nutrient": "S"}, "unsupported_nutrient_basis", "P2O5"),
        ({"rate_basis": "area"}, "unsupported_rate_basis", "أساس"),
    ],
)
def test_an_incomplete_request_is_answered_in_arabic(params, reason, said):
    out = _vra("fertilizer", _p(5), **{"allow_estimated": True, **params})
    assert _reason(out) == reason and said in _message(out)


def test_the_tool_tells_the_model_to_ask_before_requesting_an_estimate():
    from shared.ai.tool_schema import _PARAM_DESCRIPTIONS

    text = _PARAM_DESCRIPTIONS["allow_estimated"]
    assert "asked the user" in text and "never set it on your own" in text
    assert "allow_estimated to true" not in _PARAM_DESCRIPTIONS["lab_results"]


# ── the base rate is the caller's, and the result says so ───────────────────────────
@pytest.mark.parametrize("product, rows", [("lime", [_ph()]), ("seed", []), ("irrigation", [])])
def test_no_product_has_a_default_base_rate(product, rows):
    for missing in ({}, {"base_rate": 0}, {"base_rate": -3}, {"base_rate": "n/a"}):
        out = _vra(product, *rows, **missing, allow_estimated=True)
        assert out["vra_prescription"] is None, (product, missing)
        assert _reason(out) == "base_rate_required"
    stated = _vra(product, *rows, base_rate=7, allow_estimated=True)
    assert stated["vra_prescription"]["base_rate"] == 7


def test_a_texture_result_does_not_raise_the_irrigation_depth():
    out = _vra("irrigation", _clay(), base_rate=20)
    without = _vra("irrigation", base_rate=20, allow_estimated=True)
    assert set(_levels(out).values()) == {"lab_supported"}
    assert _rates(out) == _rates(without) == [20, 21.6]


def test_the_result_says_where_the_base_rate_came_from():
    product = _vra("fertilizer", _p(4))["vra_prescription"]["base_rate_basis"]
    assert product["source"] == "request_base_rate"
    assert product["calculated_from_laboratory"] is False
    assert "120 كغ/هكتار" in product["statement_ar"]
    assert "لم تحسبه نتيجة المختبر" in product["statement_ar"]
    nutrient = _vra(
        "fertilizer",
        _p(4),
        rate_basis="nutrient",
        base_rate=None,
        nutrient_rate=46,
    )["vra_prescription"]["base_rate_basis"]
    assert nutrient["source"] == "request_nutrient_rate_and_grade"
    assert "46 كغ P2O5/هكتار" in nutrient["statement_ar"]


@pytest.mark.parametrize("zone_ids", [[None], ["z-high", "z-mid", "z-low"]])
def test_a_full_lab_panel_does_not_push_the_card_over_the_tool_result_budget(zone_ids):
    from services.ai_agronomist.tool_governance import sanitize_tool_result

    uid = "0f8fad5b-d9cb-469f-a165-7086772895"  # ids as long as the stored ones
    others = """ph ec_dsm organic_matter_pct nitrogen_mg_kg potassium_mg_kg cec_cmol_kg
        calcium_carbonate_pct sand_pct silt_pct clay_pct""".split()  # all the owner stores
    rows = []
    for n, zone_id in enumerate(zone_ids):
        sample = {"zone_id": zone_id, "sample_id": f"{uid}{n}"}
        rows.append(_p(80, result_id=f"{uid}{n}-p", **sample))
        rows += [
            _row(a, 25, "%", "method", result_id=f"{uid}{n}{i}", **sample)
            for i, a in enumerate(others)
        ]
    data = _vra("fertilizer", *rows, zones=_LOW_IS_LAST, allow_estimated=True)
    basis = data["vra_prescription"]["laboratory_basis"]
    listed = len(basis["not_eligible"]) + basis.get("other_analytes_not_listed", 0)
    assert listed == len(rows), "a result that was not used is listed or counted"
    safe = sanitize_tool_result(
        {"tool": "generate_vra_prescription", "outcome": "ok", "data": data}
    )["data"]
    assert isinstance(safe, dict), "the card and its warning would not reach the user"
    assert "الفوسفور غير ناقص" in safe["warnings"][0]
