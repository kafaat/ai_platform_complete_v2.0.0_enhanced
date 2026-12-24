"""SM-03: fitting a probe against oven-dry samples, and the approval step (pure)."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 22, tzinfo=UTC)


@pytest.fixture(scope="module")
def sc():
    spec = importlib.util.spec_from_file_location(
        "soil_sensor_calibration_under_test", ROOT / "services/soil-service/sensor_calibration.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _sample(probe, w, rho=1.4):
    return {"probe_value": probe, "gravimetric_g_g": w, "bulk_density_g_cm3": rho}


# theta_v = w * rho * 100: 0.10*1.4 = 14 %, 0.15*1.4 = 21 %, 0.20*1.4 = 28 %
EXACT = [_sample(20, 0.10), _sample(40, 0.15), _sample(60, 0.20)]


def _request(samples=EXACT, **over):
    return {
        "source_id": "probe-7",
        "depth_from_cm": 10,
        "depth_to_cm": 30,
        "samples": samples,
        "built_by": "technician-3",
        **over,
    }


def test_gravimetric_becomes_volumetric_through_bulk_density(sc):
    assert sc.volumetric_pct(0.15, 1.4) == pytest.approx(21.0)


def test_the_fit_recovers_the_line_through_exact_samples(sc):
    line = sc.fit(EXACT)
    assert line["slope"] == pytest.approx(0.35) and line["intercept"] == pytest.approx(7.0)
    assert line["rmse_vwc_pct"] == pytest.approx(0.0, abs=1e-9) and line["sample_count"] == 3


def test_scattered_samples_report_their_error(sc):
    line = sc.fit([*EXACT, _sample(40, 0.18)])
    assert line["rmse_vwc_pct"] > 1.0


@pytest.mark.parametrize(
    "samples,code",
    [
        (EXACT[:2], "reference_samples_insufficient"),
        ([*EXACT[:2], {"probe_value": 50, "gravimetric_g_g": 0.2}], "sample_bulk_density_required"),
        ([*EXACT[:2], _sample(50, 0.2, rho=3.0)], "sample_bulk_density_out_of_range"),
        ([*EXACT[:2], _sample(50, 1.5)], "sample_gravimetric_out_of_range"),
        ([_sample(30, 0.1), _sample(30, 0.15), _sample(30, 0.2)], "probe_values_do_not_vary"),
        ([*EXACT[:2], _sample(float("nan"), 0.2)], "sample_probe_value_invalid"),
        # F5: a sample that is not an object is a refusal with a reason, not a server error.
        ([1, 2, 3], "sample_invalid"),
        ([*EXACT[:2], "x"], "sample_invalid"),
    ],
)
def test_unusable_samples_are_refused_with_a_reason(sc, samples, code):
    with pytest.raises(sc.CalibrationRefused) as caught:
        sc.fit(samples)
    assert caught.value.code == code


def test_a_candidate_is_not_approved_and_names_its_scope(sc):
    record = sc.candidate(calibration_id="smc_1", field_id="f1", request=_request(), now=NOW)
    assert record["status"] == "candidate" and record["unit"] == "vwc_pct"
    assert record["source_ids"] == ["probe-7"] and (
        record["depth_from_cm"],
        record["depth_to_cm"],
    ) == (10, 30)
    assert "approved_by" not in record and "valid_from" not in record


def test_approval_adds_approver_and_validity_and_keeps_the_coefficients(sc):
    cand = sc.candidate(calibration_id="smc_1", field_id="f1", request=_request(), now=NOW)
    out = sc.approved(
        cand,
        approved_by="agronomist-1",
        valid_from="2026-12-22T00:00:00+03:00",
        valid_until="2027-03-22T00:00:00+03:00",
        now=NOW,
    )
    assert out["status"] == "approved" and out["candidate_id"] == "smc_1"
    assert out["built_by"] == "technician-3" and out["approver_identity"] == "declared_unverified"
    assert (out["slope"], out["intercept"]) == (cand["slope"], cand["intercept"])
    assert cand["status"] == "candidate"  # the candidate itself is unchanged


@pytest.mark.parametrize(
    "over,code",
    [
        ({"approved_by": " "}, "approver_required"),
        ({"valid_until": "2026-12-01T00:00:00+03:00"}, "validity_invalid"),
        ({"valid_until": "2028-12-22T00:00:00+03:00"}, "validity_invalid"),
        ({"valid_from": "2026-12-22T00:00:00"}, "validity_needs_timezone"),
        # F4: four eyes on the declared names; the builder cannot approve their own candidate.
        ({"approved_by": "technician-3"}, "approver_is_builder"),
        ({"approved_by": " Technician-3 "}, "approver_is_builder"),
    ],
)
def test_an_approval_without_approver_or_with_a_bad_window_is_refused(sc, over, code):
    cand = sc.candidate(calibration_id="smc_1", field_id="f1", request=_request(), now=NOW)
    args = {
        "approved_by": "agronomist-1",
        "valid_from": "2026-12-22T00:00:00+03:00",
        "valid_until": "2027-03-22T00:00:00+03:00",
        **over,
    }
    with pytest.raises(sc.CalibrationRefused) as caught:
        sc.approved(cand, now=NOW, **args)
    assert caught.value.code == code


def test_a_candidate_without_a_builder_is_refused(sc):
    with pytest.raises(sc.CalibrationRefused) as caught:
        sc.candidate(calibration_id="smc_1", field_id="f1", request=_request(built_by=" "), now=NOW)
    assert caught.value.code == "builder_required"


def test_one_candidate_has_one_approved_id(sc):
    assert sc.approved_id("smc_1") == sc.approved_id("smc_1") != sc.approved_id("smc_2")


def test_an_approved_version_cannot_be_approved_again(sc):
    cand = sc.candidate(calibration_id="smc_1", field_id="f1", request=_request(), now=NOW)
    done = sc.approved(
        cand,
        approved_by="a",
        valid_from="2026-12-22T00:00:00+03:00",
        valid_until="2027-01-22T00:00:00+03:00",
        now=NOW,
    )
    with pytest.raises(sc.CalibrationRefused):
        sc.approved(
            done,
            approved_by="a",
            valid_from=done["valid_from"],
            valid_until=done["valid_until"],
            now=NOW,
        )


def test_the_soil_service_and_the_water_balance_agree_on_the_product_type(sc):
    sys.path.insert(0, str(ROOT / "services/sahool-platform"))
    from api.water_ledger_inputs import PRODUCT_TYPE, calibration_problem

    assert sc.PRODUCT_TYPE == PRODUCT_TYPE
    cand = sc.candidate(calibration_id="smc_1", field_id="f1", request=_request(), now=NOW)
    record = sc.approved(
        cand,
        approved_by="a",
        valid_from="2026-12-22T00:00:00+03:00",
        valid_until="2027-01-22T00:00:00+03:00",
        now=NOW,
    )
    assert (
        calibration_problem({"product_type": PRODUCT_TYPE, "status": "approved", "payload": record})
        is None
    )
    assert calibration_problem(
        {"product_type": PRODUCT_TYPE, "status": "candidate", "payload": cand}
    )
