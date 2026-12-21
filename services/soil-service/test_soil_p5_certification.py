from datetime import UTC, datetime, timezone

import pytest
from p5_certification import (
    build_calibration,
    build_learning_manifest,
    certify,
    evaluate_promotion,
)

from shared.contracts.soil.p5 import (
    FieldValidationRecord,
    ProductionCertificationRecord,
    ValidationMeasurement,
)


def rec(i, pred):
    return FieldValidationRecord(
        tenant_id="t",
        field_id=f"f{i % 5}",
        governorate="Al Jawf",
        crop="wheat",
        campaign_id="c",
        accepted=True,
        measurements=[
            ValidationMeasurement(
                property_name="ec_ds_m",
                measured_value=2.0 + (i % 3) * 0.1,
                predicted_value=pred,
                unit="dS/m",
                method="lab",
                observed_at=datetime.now(UTC),
                evidence_id=f"e{i}",
            )
        ],
    )


def test_calibration_and_promotion():
    rows = [rec(i, 2.05 + (i % 3) * 0.1) for i in range(30)]
    a = build_calibration(
        tenant_id="t",
        governorate="Al Jawf",
        crop="wheat",
        product_type="salinity",
        dataset_version="d1",
        model_version="m1",
        records=rows,
        minimum_samples=25,
        training_field_ids=["outside"],
    )
    d = evaluate_promotion(a)
    assert a.status == "candidate"
    assert abs(a.metrics[0].mae - 0.05) < 1e-9
    assert not d.promotable and d.reasons == ["ec_ds_m:spatial_cv"]
    from shared.contracts.soil.p5 import AcceptanceThreshold, RegionalCalibrationArtifact

    descriptive = AcceptanceThreshold(
        property_name="ec_ds_m", product_type="salinity", require_spatial_cv=False
    )
    assert evaluate_promotion(a, [descriptive]).promotable
    legacy = a.model_dump()
    legacy["metrics"][0]["spatial_cv"] = True
    legacy["metrics"][0].pop("field_diversity_passed")
    assert not evaluate_promotion(RegionalCalibrationArtifact.model_validate(legacy)).promotable
    assert not evaluate_promotion(a.model_copy(update={"product_type": "unknown"})).promotable


def test_certification_fail_closed_and_dual_approval():
    r = ProductionCertificationRecord(
        tenant_id="t",
        release_ref="r",
        environment="prod",
        migrations_applied_through="v165",
        rls_passed=True,
        concurrency_passed=True,
        e2e_passed=True,
        lineage_passed=True,
        performance_passed=True,
        calibration_passed=True,
        certified_by=["a"],
    )
    assert not certify(r).certified
    r.certified_by = ["a", "b"]
    r.blockers = []
    assert certify(r).certified


def _certification_record(reviewers, **updates):
    data = {
        "tenant_id": "t",
        "release_ref": "r",
        "environment": "prod",
        "migrations_applied_through": "v165",
        "rls_passed": True,
        "concurrency_passed": True,
        "e2e_passed": True,
        "lineage_passed": True,
        "performance_passed": True,
        "calibration_passed": True,
        "certified_by": reviewers,
    }
    data.update(updates)
    return ProductionCertificationRecord(**data)


@pytest.mark.parametrize(
    ("reviewers", "reason"),
    [
        ([], "dual_certification_required"),
        (["reviewer-a"], "dual_certification_required"),
        (["reviewer-a", "reviewer-a"], "duplicate_certifier_identity"),
        (["reviewer-a", " reviewer-a "], "duplicate_certifier_identity"),
        (["", ""], "invalid_certifier_identity"),
        ([" ", "\t"], "invalid_certifier_identity"),
        (["reviewer-a", ""], "invalid_certifier_identity"),
        (["reviewer-a", "reviewer-b", ""], "invalid_certifier_identity"),
        (["reviewer-a", "reviewer-b", "reviewer-a"], "duplicate_certifier_identity"),
    ],
)
def test_certification_requires_distinct_nonempty_identities(reviewers, reason):
    # A caller-supplied True must not bypass evaluation of the submitted evidence.
    record = _certification_record(reviewers, certified=True)
    result = certify(record)
    assert result.certified is False
    assert reason in result.blockers
    assert result.certified_by == reviewers  # Preserve the submitted audit evidence.
    before = list(result.blockers)
    assert certify(result).blockers == before


@pytest.mark.parametrize(
    "reviewers",
    [["reviewer-a", "reviewer-b"], ["reviewer-a", "reviewer-b", "reviewer-c"]],
)
def test_certification_accepts_distinct_service_attested_identities(reviewers):
    result = certify(_certification_record(reviewers))
    assert result.certified is True
    assert result.blockers == []


@pytest.mark.parametrize(
    "gate", ["rls", "concurrency", "e2e", "lineage", "performance", "calibration"]
)
def test_distinct_identities_do_not_bypass_a_failed_gate(gate):
    result = certify(
        _certification_record(["reviewer-a", "reviewer-b"], **{f"{gate}_passed": False})
    )
    assert result.certified is False
    assert f"{gate}_not_passed" in result.blockers


def test_distinct_identities_preserve_external_blockers():
    result = certify(
        _certification_record(["reviewer-a", "reviewer-b"], blockers=["evidence_unverified"])
    )
    assert result.certified is False
    assert result.blockers == ["evidence_unverified"]


def test_learning_manifest_requires_scale_diversity_and_lineage():
    rows = [
        {
            "learning_id": f"l{i}",
            "eligible_for_training": True,
            "field_id": f"f{i % 5}",
            "action_type": "gypsum_rate",
            "source_profile_hash": "h",
            "outcome_id": f"o{i}",
        }
        for i in range(30)
    ]
    m = build_learning_manifest(
        tenant_id="t",
        name="n",
        version="1",
        learning_rows=rows,
        feature_schema_version="f1",
        target_schema_version="t1",
    )
    assert m.eligible_for_training and m.train_count + m.validation_count + m.test_count == 30
