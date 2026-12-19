"""Spatial calibration is opt-in and bound to the exact owner measurements."""

from datetime import UTC, datetime

import pytest
from p5_certification import build_calibration, evaluate_promotion
from spatial_validation import MODEL

from shared.contracts.soil.p5 import FieldValidationRecord, RegionalCalibrationArtifact

pytestmark = pytest.mark.unit


def _rows():
    return [
        FieldValidationRecord(
            validation_id=f"v{i}",
            field_id=f"f{i}",
            tenant_id="t",
            governorate="Al Jawf",
            campaign_id="c",
            season_id="2026",
            accepted=True,
            sample_point={"latitude": 16.02, "longitude": 44.02 + i * 0.06},
            gps_accuracy_m=5,
            measurements=[
                {
                    "property_name": "ec_ds_m",
                    "measured_value": 2 + i * 0.1,
                    "predicted_value": 800,
                    "unit": "dS/m",
                    "method": "saturation_extract_25c",
                    "depth_cm": 20,
                    "observed_at": datetime(2026, 8, 1, tzinfo=UTC),
                    "evidence_id": f"e{i}",
                }
            ],
        )
        for i in range(30)
    ]


def _build(rows, product="salinity"):
    return build_calibration(
        records=rows,
        tenant_id="t",
        governorate="Al Jawf",
        crop=None,
        product_type=product,
        model_version=MODEL,
        dataset_version="d1",
    )


def test_spatial_replay_and_oof_membership():
    rows = _rows()
    artifact = RegionalCalibrationArtifact.model_validate_json(_build(rows).model_dump_json())
    assert artifact.metrics[0].mae < 0.25
    assert not evaluate_promotion(artifact).promotable
    decision = evaluate_promotion(artifact, source_records=reversed(rows))
    assert decision.promotable
    assert decision.evaluated_metrics[0]["metric"]["spatial_cv"] is True
    seen = []
    evidence = artifact.spatial_evidence
    blocks = evidence["blocks_by_field"]
    for fold in evidence["folds"]:
        seen.extend(fold["predictions"])
        assert not set(fold["train_fields"]).intersection(fold["test_fields"])
        assert all(
            blocks[f] != blocks[t] for f in fold["train_fields"] for t in fold["test_fields"]
        )
    assert sorted(seen) == artifact.source_validation_ids


def test_holdout_label_independence_and_neighbor_purge():
    rows = _rows()
    rows[0].sample_point.longitude = 44.0499
    rows[1].sample_point.longitude = 44.0501

    def held():
        folds = _build(rows).spatial_evidence["folds"]
        return next(f for f in folds if "v0" in f["predictions"])

    before = held()
    assert "f1" not in before["train_fields"]
    rows[0].measurements[0].measured_value = 40
    assert before["predictions"] == held()["predictions"]


@pytest.mark.parametrize("kind", ["metric", "sample", "flag", "fold", "hash", "model"])
def test_modified_artifact_or_source_never_promotes(kind):
    rows = _rows()
    a = _build(rows)
    if kind == "metric":
        a.metrics[0].mae = 0
    elif kind == "sample":
        rows[0].measurements[0].measured_value += 0.01
    elif kind == "flag":
        a.metrics[0].spatial_cv = True
    elif kind == "fold":
        a.spatial_evidence["folds"][0]["train_fields"].clear()
    elif kind == "hash":
        a.training_data_hash = "forged"
    elif kind == "model":
        a.model_version = "unrelated"
    assert not evaluate_promotion(a, source_records=rows).promotable


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("field_id", "f1"),
        ("validation_id", "v1"),
        ("sample_point", None),
        ("tenant_id", "foreign"),
        ("season_id", "other"),
        ("accepted", False),
        ("gps_accuracy_m", 55),
        ("unit", "mS/m"),
        ("measured_value", float("nan")),
        ("evidence_id", "e1"),
        ("depth_cm", 40),
        ("method", "1:5"),
        ("method", ""),
    ],
)
def test_bad_sources_rejected(key, value):
    rows = _rows()
    setattr(rows[0] if hasattr(rows[0], key) else rows[0].measurements[0], key, value)
    with pytest.raises(ValueError):
        _build(rows)


def test_unknown_depth_and_single_block_rejected():
    rows = _rows()
    for r in rows:
        r.measurements[0].depth_cm = None
    with pytest.raises(ValueError):
        _build(rows)
    for r in rows:
        r.measurements[0].depth_cm = 20
        r.sample_point.longitude = 44.01
    with pytest.raises(ValueError):
        _build(rows)


def test_clay_model_passes_and_poor_performance_stays_blocked():
    rows = _rows()
    for r in rows:
        m = r.measurements[0]
        m.property_name, m.unit, m.method = "clay_pct", "%", "hydrometer"
    assert evaluate_promotion(_build(rows, "texture_probability"), source_records=rows).promotable
    for i, r in enumerate(rows):
        r.measurements[0].measured_value = 100 * (i % 2)
    result = evaluate_promotion(_build(rows, "texture_probability"), source_records=rows)
    assert not result.promotable and "clay_pct:mae" in result.reasons
