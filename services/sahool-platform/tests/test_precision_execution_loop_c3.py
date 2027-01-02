from __future__ import annotations

from copy import deepcopy

import pytest
from api.machinery_export import generate_export_package
from core.machinery_as_applied import PassCoverage, verify_machinery_as_applied
from core.yield_map_processing import process_yield_records


def _row(i, y, *, moisture=12.0, lon=44.0, lat=15.0):
    return {
        "record_id": f"r{i}",
        "source_record_id": f"s{i}",
        "longitude": lon + i * 0.0001,
        "latitude": lat + i * 0.0001,
        "yield_kg_ha": y,
        "moisture_pct": moisture,
        "harvested_at": f"2026-08-01T10:{i:02d}:00+00:00",
        "record_sha256": f"{i:064x}"[-64:],
    }


def test_yield_processing_is_non_destructive_deterministic_and_removes_extreme_outlier():
    rows = [_row(i, y) for i, y in enumerate([4000, 4100, 3900, 4050, 3950, 50000], start=1)]
    original = deepcopy(rows)
    a = process_yield_records(source_sha256="a" * 64, rows=rows, standard_moisture_pct=14.0)
    b = process_yield_records(source_sha256="a" * 64, rows=rows, standard_moisture_pct=14.0)
    assert rows == original
    assert a.processing_digest == b.processing_digest
    assert a.outlier_record_count == 1
    assert a.accepted_record_count == 5
    assert a.moisture_adjusted_count == 5
    assert {s.productivity_class for s in a.samples} <= {"low", "medium", "high"}


def test_yield_processing_deduplicates_only_projection_not_raw_evidence():
    a = _row(1, 4000)
    dup = dict(a, record_id="different-record-id", source_record_id="different-source")
    projection = process_yield_records(source_sha256="b" * 64, rows=[a, dup])
    assert projection.raw_record_count == 2
    assert projection.accepted_record_count == 1
    assert projection.duplicate_record_count == 1


def _profile():
    return {
        "profile_id": "mp1",
        "equipment_id": "eq1",
        "vendor": "generic_isobus",
        "controller_model": "TC",
        "task_controller_version": "4.3",
        "supported_units": ["kg/ha"],
        "supports_isoxml": True,
        "active": True,
    }


def _prescription():
    return {
        "prescription_id": "rx1",
        "field_id": "f1",
        "season_id": "s1",
        "name": "N plan",
        "product_type": "fertility",
        "zones": [
            {
                "zone_id": "mz-low",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[44, 15], [44.1, 15], [44.1, 15.1], [44, 15.1], [44, 15]]],
                },
                "rate": 100.0,
                "unit": "kg/ha",
                "rate_basis": "product",
                "product_ref": "urea 46-0-0",
                "source_lineage": {"yield_processing_digest": "c" * 64},
            },
            {
                "zone_id": "mz-high",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [[44.1, 15], [44.2, 15], [44.2, 15.1], [44.1, 15.1], [44.1, 15]]
                    ],
                },
                "rate": 80.0,
                "unit": "kg/ha",
                "rate_basis": "product",
                "product_ref": "urea 46-0-0",
                "source_lineage": {"yield_processing_digest": "c" * 64},
            },
        ],
    }


def test_machine_artifact_freezes_prescription_and_zone_lineage():
    pkg = generate_export_package(
        _prescription(), _profile(), approved_recommendation_id="rx1", crop="wheat"
    )
    assert len(pkg.prescription_digest) == 64
    assert len(pkg.zone_lineage_digest) == 64
    xml = pkg.taskdata_xml.decode()
    assert "mz-low" in xml and "mz-high" in xml


def test_as_applied_verified_success_is_bound_to_artifact_and_prescription():
    pkg = generate_export_package(
        _prescription(), _profile(), approved_recommendation_id="rx1", crop="wheat"
    )
    receipt = {
        "receipt_id": "receipt-1",
        "observed_at": "2026-08-17T12:00:00Z",
        "device_id": "eq1",
        "device_identity_verified": True,
        "package_sha256": pkg.package_sha256,
        "prescription_digest": pkg.prescription_digest,
        "applied_zones": [
            {"zone_id": "mz-low", "actual_rate": 101, "unit": "kg/ha"},
            {"zone_id": "mz-high", "actual_rate": 79, "unit": "kg/ha"},
        ],
    }
    truth = verify_machinery_as_applied(
        artifact_id="artifact-1",
        expected_package_sha256=pkg.package_sha256,
        expected_prescription_digest=pkg.prescription_digest,
        expected_zones=_prescription()["zones"],
        receipt=receipt,
        allowed_rate_variance_pct=3.0,
    )
    assert truth.verification_state == "verified_success"
    assert truth.outcome_eligible is True
    assert len(truth.as_applied_digest) == 64


def test_as_applied_rate_deviation_is_verified_failure_but_still_outcome_evidence():
    pkg = generate_export_package(
        _prescription(), _profile(), approved_recommendation_id="rx1", crop="wheat"
    )
    receipt = {
        "receipt_id": "receipt-2",
        "observed_at": "2026-08-17T12:00:00Z",
        "device_id": "eq1",
        "device_identity_verified": True,
        "package_sha256": pkg.package_sha256,
        "prescription_digest": pkg.prescription_digest,
        "applied_zones": [
            {"zone_id": "mz-low", "actual_rate": 130, "unit": "kg/ha"},
            {"zone_id": "mz-high", "actual_rate": 80, "unit": "kg/ha"},
        ],
    }
    truth = verify_machinery_as_applied(
        artifact_id="artifact-1",
        expected_package_sha256=pkg.package_sha256,
        expected_prescription_digest=pkg.prescription_digest,
        expected_zones=_prescription()["zones"],
        receipt=receipt,
        allowed_rate_variance_pct=3.0,
    )
    assert truth.verification_state == "verified_failure"
    assert truth.outcome_eligible is True
    assert "zone_rate_variance_exceeded:mz-low" in truth.limitations


def test_as_applied_unverified_device_is_not_outcome_eligible():
    pkg = generate_export_package(
        _prescription(), _profile(), approved_recommendation_id="rx1", crop="wheat"
    )
    receipt = {
        "receipt_id": "receipt-3",
        "observed_at": "2026-08-17T12:00:00Z",
        "device_id": "eq1",
        "device_identity_verified": False,
        "package_sha256": pkg.package_sha256,
        "prescription_digest": pkg.prescription_digest,
        "applied_zones": [
            {"zone_id": "mz-low", "actual_rate": 100, "unit": "kg/ha"},
            {"zone_id": "mz-high", "actual_rate": 80, "unit": "kg/ha"},
        ],
    }
    truth = verify_machinery_as_applied(
        artifact_id="artifact-1",
        expected_package_sha256=pkg.package_sha256,
        expected_prescription_digest=pkg.prescription_digest,
        expected_zones=_prescription()["zones"],
        receipt=receipt,
        allowed_rate_variance_pct=3.0,
    )
    assert truth.verification_state == "unverified"
    assert truth.outcome_eligible is False


def test_prescription_boundary_canonicalizes_vra_aliases_for_machine_export():
    from api.routers.prescriptions import PrescriptionCreateRequest

    req = PrescriptionCreateRequest(
        prescription_id="rx-vra",
        season_id="s1",
        name="N VRA",
        product_type="fertilizer",
        zones=[
            {
                "zone_id": "mz1",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[44, 15], [44.1, 15], [44.1, 15.1], [44, 15.1], [44, 15]]],
                },
                "rate": 100,
                "unit": "kg_ha",
                "source_lineage": {"yield_processing_digest": "d" * 64},
            }
        ],
    )
    assert req.product_type == "fertility"
    assert req.zones[0].unit == "kg/ha"
    assert req.zones[0].source_lineage["yield_processing_digest"] == "d" * 64


def _check_receipt(
    rows, *, expected=10, tolerance=5, at="2025-01-01T00:00:00Z", expected_task_id=None, **evidence
):
    return verify_machinery_as_applied(
        artifact_id="a",
        expected_package_sha256="p",
        expected_prescription_digest="d",
        expected_zones=[dict(zone_id="A", rate=expected, unit="kg/ha")],
        receipt=dict(
            receipt_id="r",
            observed_at=at,
            device_id="m",
            device_identity_verified=True,
            package_sha256="p",
            prescription_digest="d",
            applied_zones=rows,
            **evidence,
        ),
        expected_task_id=expected_task_id,
        allowed_rate_variance_pct=tolerance,
    )


def test_duplicate_unplanned_and_malformed_zones_cannot_verify():
    row = dict(zone_id="A", actual_rate=10, unit="kg/ha")
    for extra in [row, dict(row, zone_id="B"), {}, None]:
        receipt = _check_receipt([row, extra])
        assert receipt.verification_state == "unverified"
        assert not receipt.outcome_eligible


def test_invalid_rates_or_naive_timestamp_cannot_verify():
    row = dict(zone_id="A", actual_rate=10, unit="kg/ha")
    for rate in [-1, True, float("nan"), float("inf")]:
        assert not _check_receipt([dict(row, actual_rate=rate)]).outcome_eligible
        with pytest.raises(ValueError):
            _check_receipt([row], tolerance=rate)
        with pytest.raises(ValueError):
            _check_receipt([row], expected=rate)
    with pytest.raises(ValueError):
        _check_receipt([row], at="2025-01-01")


def test_zero_rate_exclusion_zone_has_no_defined_percent_error():
    import json

    truth = _check_receipt([dict(zone_id="A", actual_rate=1, unit="kg/ha")], expected=0)
    assert truth.verification_state == "verified_failure"
    assert truth.to_dict()["zone_variances"][0]["variance_pct"] is None
    json.dumps(truth.to_dict(), allow_nan=False)


def test_machine_cannot_supply_its_own_coverage_or_an_impossible_projection():
    zone = dict(zone_id="A", actual_rate=10, unit="kg/ha")
    with pytest.raises(ValueError, match="computed from passes"):
        _check_receipt([zone], pass_coverage={"uncovered_m2": 0})
    with pytest.raises(ValueError, match="invalid field coverage"):
        PassCoverage(100, 101, 0, "a" * 64)
    with pytest.raises(ValueError, match="invalid projected geometry digest"):
        PassCoverage(100, 0, 0, "z" * 64)


def test_receipt_cannot_drop_task_evidence_or_rewrite_the_timeline():
    zone = dict(zone_id="A", actual_rate=10, unit="kg/ha")
    start = dict(task_id="task", state="started", observed_at="2024-12-31T23:59:00Z")
    end = dict(start, state="completed", observed_at="2025-01-01T00:00:00Z")

    def verify(**evidence):
        return _check_receipt([zone], expected_task_id="task", **evidence)

    assert verify(task_events=[start, end]).outcome_eligible
    with pytest.raises(ValueError, match="missing task history"):
        verify()
    with pytest.raises(ValueError, match="timeline and expected identity"):
        verify(task_events=[])
    with pytest.raises(ValueError, match="invalid task event"):
        verify(task_events=[start, dict(end, override=True)])
    with pytest.raises(ValueError, match="task timestamp missing"):
        verify(task_events=[start, dict(end, observed_at="")])
    for bad_time in (start["observed_at"], "2025-01-01T00:00:01Z", "2025-01-01T00:00:00"):
        with pytest.raises(ValueError, match="invalid task event time"):
            verify(task_events=[start, dict(end, observed_at=bad_time)])
    with pytest.raises(ValueError, match="inconsistent task summary"):
        verify(task_events=[start, end], task_state="interrupted")
