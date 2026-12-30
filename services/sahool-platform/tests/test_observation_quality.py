from datetime import date, timedelta

import pytest
import validate_observations as gate
from core.canonical_field_state import DecisionScope
from core.observation_quality import field_observations

DAY = date(2026, 1, 2)
SCOPE = DecisionScope("tenant", "farm", "field", "season", "material", "policy")


def accepted(**kwargs):
    return field_observations(
        SCOPE,
        **{
            "as_of": DAY,
            "sowing_date": DAY,
            "cultivar": "named",
            "area_ha": 2.5,
            "soil": {},
            "water": None,
            "phi_refs": (),
            **kwargs,
        },
    )


def sample(**kwargs):
    return {
        "available": True,
        "result_id": "lab",
        "sampled_on_source": "sampled_on",
        "sampled_on": DAY,
        "value": 0.0,
        "analyte": "ec_dsm",
        "unit": "dS/m",
        "whole_field_review": True,
        **kwargs,
    }


def test_files_cannot_raise_the_grade(tmp_path):
    for name in (
        "farm_map.yaml",
        "well_specs.yaml",
        "yield_history.csv",
        "economics.yaml",
        "weather.json",
        "soil.json",
        "observations.csv",
        "O1",
        "S3.csv",
    ):
        (tmp_path / name).touch()
    assert gate.available_observables(tmp_path) == set()
    assert gate.validate(tmp_path)["quality_grade"] == "BLOCKED"


@pytest.mark.parametrize(
    "bad",
    [
        {"sampled_on": DAY - timedelta(days=1200)},
        {"sampled_on": DAY + timedelta(days=1)},
        {"sampled_on_source": "created_at"},
        {"value": True},
        {"value": float("inf")},
        {"value": -1},
        {"result_id": None},
    ],
)
def test_unsuitable_soil_never_removes_unrelated_evidence(bad):
    data = accepted(soil={"ec_dsm": sample(**bad)})
    assert gate.available_observables(data) == {"O1", "O2", "O5"}
    assert "S3" in gate.validate(data)["blocking_observables"]


def test_zero_measurement_and_every_active_water_source_required():
    clear = {"status": "clear", "water_ec_ds_m": 0.0, "water_quality_sample_id": "w"}
    water = {"enforced": True, "source_verdicts": [clear]}
    data = accepted(
        soil={"ec_dsm": sample(), "ph": sample(analyte="ph", unit="1", value=7.5)},
        water=water,
        phi_refs=("spray",),
    )
    assert gate.available_observables(data) == {"S3", "S4", "I3", "L3", "O1", "O2", "O5"}
    water["source_verdicts"].append({**clear, "status": "blocked"})
    assert "I3" not in gate.available_observables(accepted(water=water))
    assert (
        gate.available_observables(
            accepted(sowing_date=DAY + timedelta(days=1), cultivar=" ", area_ha=0)
        )
        == set()
    )


@pytest.mark.parametrize("mismatch", ["field_id", "season_id", "tenant_id", "farm_id"])
def test_wrong_scope_is_rejected(mismatch):
    with pytest.raises(ValueError, match="decision_scope_mismatch"):
        accepted(soil={"ec_dsm": sample(**{mismatch: "elsewhere"})})


def test_every_matrix_code_has_a_reader_and_only_observed_values_count():
    from core.observation_quality import OBSERVATION_READERS

    data = accepted()
    report = gate.validate(data)
    measured = gate.available_observables(data)
    missing = set(report["missing_supported"])
    unsupported = set(report["unsupported_observables"])
    assert missing | measured == OBSERVATION_READERS.keys()
    assert not (missing & measured or unsupported & (missing | measured))
    assert {row["id"] for row in gate.load_matrix()} == missing | measured | unsupported
    assert not unsupported and {"G1", "S3", "C7", "M3"} <= missing and "O5" in measured
    assert len(OBSERVATION_READERS) == 62
    assert not unsupported.intersection(gate.load_fallback()["no_fallback_allowed"])


def test_missing_water_identity_never_overrides_an_explicit_conflict():
    with pytest.raises(ValueError, match="scope_mismatch"):
        accepted(water={"enforced": True, "source_verdicts": [{"tenant_id": "another"}]})


def percentages():
    return {
        analyte: sample(
            analyte=analyte,
            unit="%",
            value=amount,
            method_code=method,
            sample_id="a",
            result_id=analyte,
        )
        for analyte, amount, method in (
            ("organic_matter_pct", 0, "Walkley-Black"),
            ("sand_pct", 40, "hydrometer"),
            ("silt_pct", 40, "hydrometer"),
            ("clay_pct", 20, "hydrometer"),
        )
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"sample_id": "b"},
        {"unit": "g/kg"},
        {"method_code": "unknown"},
        {"value": 33},
        {"sampled_on": DAY - timedelta(days=2)},
        {"value": True},
        {"whole_field_review": False},
        {"value": 10**310},
    ],
)
def test_texture_needs_one_reviewed_hydrometer_sample_and_cannot_erase_organic_matter(bad):
    soil = percentages()
    assert gate.available_observables(accepted(soil=soil)) >= {"S7", "S8"}
    soil["clay_pct"].update(bad)
    evidence = dict(accepted(soil=soil).evidence)
    assert evidence["S7"] == "organic_matter_pct"
    assert "S8" not in evidence


@pytest.mark.parametrize(
    "change", [{"unit": "mS/cm"}, {"whole_field_review": False}, {"unit": None}]
)
def test_approved_chemistry_cannot_lose_units_or_be_a_single_zone(change):
    data = accepted(soil={"ec_dsm": sample(**change), "ph": sample(analyte="ph", **change)})
    assert {"S3", "S4"} <= set(gate.validate(data)["blocking_observables"])


def _water_source(**kwargs):
    return {
        "water_source_id": "w1",
        "water_quality_sample_id": "lab1",
        "sampled_at": "2026-01-01T00:00:00+00:00",
        "water_quality_tier": "certified",
        "certified_lab_ph": 0,
        "status": "clear",
        "water_ec_ds_m": 1.2,
        **kwargs,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"certified_lab_ph": -1},
        {"certified_lab_ph": 14.01},
        {"certified_lab_ph": True},
        {"certified_lab_ph": float("nan")},
        {"certified_lab_ph": "7.3"},
        {"certified_lab_ph": None},
        {"sampled_at": "2026-01-01T00:00:00+01:00"},
        {"sampled_at": "2026-01-03T01:00:00+00:00"},
        {"sampled_at": "2026-01-01"},
        {"sampled_at": None},
        {"water_quality_tier": "field_validated"},
        {"water_quality_sample_id": "lab1"},
        {"water_source_id": "w1"},
    ],
)
def test_monthly_water_ph_requires_every_distinct_lab_source_without_removing_ec(bad):
    other = _water_source(water_source_id="w2", water_quality_sample_id="lab2", certified_lab_ph=14)
    proof = {"enforced": True, "source_verdicts": [_water_source(), other]}
    assert dict(accepted(water=proof).evidence)["I4"] == "lab1,lab2"
    other.update(bad)
    report = gate.validate(accepted(water=proof))
    assert "I4" in report["missing_supported"] and "I3" not in report["missing_supported"]


def test_monthly_water_ph_does_not_clear_a_salinity_block():
    source = _water_source(status="blocked", water_ec_ds_m=None)
    water = {"enforced": True, "source_verdicts": [source]}
    evidence = accepted(water=water)
    assert "I3" in gate.validate(evidence)["blocking_observables"]
    assert dict(evidence.evidence)["I4"] == "lab1"
    assert "I4" not in dict(accepted(water={**water, "enforced": False}).evidence)
