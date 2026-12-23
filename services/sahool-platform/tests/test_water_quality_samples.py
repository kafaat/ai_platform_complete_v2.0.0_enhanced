"""WAT-11 writer rules (api.canonical_well_capability); the HTTP path is measured live in
tests_v9/test_water_quality_writer_live_pg.py."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from api import canonical_well_capability as wq
from pydantic import ValidationError

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)


def _req(**kw):
    kw.setdefault("sampled_at", NOW - timedelta(days=2))
    return wq.WaterQualitySampleRequest(**kw)


def test_sar_follows_its_definition_in_meq_per_litre():
    # Na 10, Ca 3, Mg 5 → 10 / sqrt(4) = 5
    assert wq.sar_from_ions(Decimal(10), Decimal(3), Decimal(5)) == Decimal(5)
    assert wq.sar_from_ions(Decimal(1), Decimal(0), Decimal(0)) is None


def test_a_sample_must_observe_something_and_not_be_in_the_future():
    assert wq.water_quality_sample_problem(_req(), NOW) == "water_quality_no_observation"
    late = _req(ec_ds_m=Decimal("1.2"), sampled_at=NOW + timedelta(minutes=6))
    assert wq.water_quality_sample_problem(late, NOW) == "water_quality_sampled_in_future"
    assert wq.water_quality_sample_problem(_req(ec_ds_m=Decimal("1.2")), NOW) is None


@pytest.mark.parametrize("quality", ["field_validated", "certified"])
def test_a_decision_grade_sample_needs_a_laboratory_and_a_report(quality):
    bare = _req(ec_ds_m=Decimal("1.2"), quality=quality)
    assert (
        wq.water_quality_sample_problem(bare, NOW)
        == "water_quality_decision_grade_needs_laboratory_report"
    )
    no_report = _req(ec_ds_m=Decimal("1.2"), quality=quality, laboratory="Lab A")
    assert wq.water_quality_sample_problem(no_report, NOW) is not None
    full = _req(ec_ds_m=Decimal("1.2"), quality=quality, laboratory="Lab A", report_ref="R-1")
    assert wq.water_quality_sample_problem(full, NOW) is None
    # estimated and measured samples never reach a decision, so they need neither
    assert (
        wq.water_quality_sample_problem(_req(ec_ds_m=Decimal("1.2"), quality="estimated"), NOW)
        is None
    )


def test_a_sar_that_contradicts_the_ions_is_refused_within_rounding():
    ions = {"sodium_meq_l": Decimal(10), "calcium_meq_l": Decimal(3), "magnesium_meq_l": Decimal(5)}
    assert (
        wq.water_quality_sample_problem(_req(sar=Decimal("5.04"), **ions), NOW) is None
    )  # rounding
    assert wq.water_quality_sample_problem(_req(sar=Decimal("6"), **ions), NOW) == (
        "water_quality_sar_contradicts_ions"
    )
    zero_divalent = {**ions, "calcium_meq_l": Decimal(0), "magnesium_meq_l": Decimal(0)}
    assert wq.water_quality_sample_problem(_req(sar=Decimal(5), **zero_divalent), NOW) == (
        "water_quality_sar_undefined_for_ions"
    )
    # Partial ions are recorded as observed; SAR is not checked against what is unknown.
    assert (
        wq.water_quality_sample_problem(_req(sar=Decimal(9), sodium_meq_l=Decimal(10)), NOW) is None
    )


@pytest.mark.parametrize(
    "field,value",
    [("ec_ds_m", "-1"), ("ph", "14.5"), ("sodium_meq_l", "NaN"), ("sar", "Infinity")],
)
def test_values_outside_their_physical_range_are_rejected(field, value):
    with pytest.raises(ValidationError):
        _req(**{field: Decimal(value)})


def test_naive_times_and_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        wq.WaterQualitySampleRequest(sampled_at=datetime(2026, 12, 1), ec_ds_m=Decimal(1))
    with pytest.raises(ValidationError):
        _req(ec_ds_m=Decimal(1), potassium_meq_l=Decimal(1))


def test_only_observed_columns_are_written_and_zero_is_observed():
    req = _req(ec_ds_m=Decimal(0), sodium_meq_l=Decimal("2.5"))
    columns = wq.water_quality_observed_columns(req)
    assert columns == ["ec_ds_m", "sodium_meq_l"]
    sql = wq.water_quality_insert_sql(columns)
    assert "calcium_meq_l" not in sql and "sar" not in sql
    assert sql.count("$") == 8


def test_evidence_names_the_recorder_and_the_decision_grade_approver():
    measured = wq.water_quality_evidence(_req(ec_ds_m=Decimal(1), report_ref="R-9"), "u1")
    assert measured == {
        "writer": "wat11_water_quality_samples",
        "recorded_by": "u1",
        "report_ref": "R-9",
    }
    certified = wq.water_quality_evidence(
        _req(ec_ds_m=Decimal(1), quality="certified", laboratory="L", report_ref="R"), "u2"
    )
    assert certified["decision_grade_approved_by"] == "u2"


def test_the_decision_grade_labels_are_the_ones_the_salinity_gate_accepts():
    storable = {"estimated", "measured", "field_validated", "certified"}  # v170 CHECK
    assert wq.WQ_DECISION_GRADE_QUALITIES == wq.DECISION_GRADE_SAMPLE_QUALITIES & storable


def test_the_sar_tolerance_is_the_larger_of_a_tenth_and_five_percent():
    ions = {"sodium_meq_l": Decimal(10), "calcium_meq_l": Decimal(3), "magnesium_meq_l": Decimal(5)}
    # computed SAR 5.0: tolerance max(0.1, 0.25) = 0.25
    assert wq.water_quality_sample_problem(_req(sar=Decimal("5.25"), **ions), NOW) is None
    assert wq.water_quality_sample_problem(_req(sar=Decimal("5.26"), **ions), NOW) == (
        "water_quality_sar_contradicts_ions"
    )
    # computed SAR 1.0 (Na 1, Ca 1, Mg 1): the absolute floor 0.1 applies
    small = {"sodium_meq_l": Decimal(1), "calcium_meq_l": Decimal(1), "magnesium_meq_l": Decimal(1)}
    assert wq.water_quality_sample_problem(_req(sar=Decimal("1.1"), **small), NOW) is None
    assert wq.water_quality_sample_problem(_req(sar=Decimal("1.11"), **small), NOW) == (
        "water_quality_sar_contradicts_ions"
    )


def test_an_implausibly_old_sample_date_is_refused():
    old = _req(ec_ds_m=Decimal(1), sampled_at=datetime(1, 1, 1, tzinfo=UTC))
    assert wq.water_quality_sample_problem(old, NOW) == "water_quality_sampled_at_implausible"
