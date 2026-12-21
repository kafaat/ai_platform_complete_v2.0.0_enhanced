"""P5 calibration: repeated rows must not inflate n, and leakage must be real."""

from datetime import UTC, datetime

import pytest
from p5_certification import build_calibration, build_learning_manifest, evaluate_promotion

from shared.contracts.soil.p5 import FieldValidationRecord, ValidationMeasurement

pytestmark = pytest.mark.unit


def _rec(i, *, field_id=None, vid=None, pred=None):
    kw = {"validation_id": vid} if vid else {}
    return FieldValidationRecord(
        tenant_id="t",
        field_id=field_id or f"f{i % 5}",
        governorate="Al Jawf",
        crop="wheat",
        campaign_id="c",
        accepted=True,
        measurements=[
            ValidationMeasurement(
                property_name="ec_ds_m",
                measured_value=2.0 + (i % 3) * 0.1,
                predicted_value=pred if pred is not None else 2.05 + (i % 3) * 0.1,
                unit="dS/m",
                method="lab",
                observed_at=datetime.now(UTC),
                evidence_id=f"e{i}",
            )
        ],
        **kw,
    )


def _build(records, **kw):
    return build_calibration(
        tenant_id="t",
        governorate="Al Jawf",
        crop="wheat",
        product_type="salinity",
        dataset_version="d1",
        model_version="m1",
        records=records,
        minimum_samples=kw.pop("minimum_samples", 3),
        **kw,
    )


def test_three_records_repeated_ten_times_count_as_three_and_fail_leakage():
    base = [_rec(i, field_id=f"f{i}") for i in range(3)]
    rows = [r.model_copy() for r in base for _ in range(10)]
    a = _build(rows, minimum_samples=3)
    (metric,) = a.metrics
    assert metric.n == 3  # not 30
    assert a.source_validation_ids == sorted(r.validation_id for r in base)
    assert a.leakage_checks_passed is False
    d = evaluate_promotion(a)
    assert d.promotable is False
    assert "leakage_checks_failed" in d.reasons


def test_duplicate_measurement_rows_do_not_inflate_n_with_25_floor():
    base = [_rec(i, field_id=f"f{i}") for i in range(3)]
    rows = [r.model_copy() for r in base for _ in range(10)]
    a = _build(rows, minimum_samples=25)
    assert a.metrics[0].n == 3
    assert a.status == "insufficient_data"


def test_unique_records_pass_leakage():
    a = _build([_rec(i) for i in range(30)], minimum_samples=25, training_field_ids=["other"])
    assert a.leakage_checks_passed is True
    assert a.metrics[0].n == 30
    assert a.metrics[0].field_diversity_passed is True
    assert a.metrics[0].spatial_cv is False


def test_training_field_overlap_fails_leakage():
    rows = [_rec(i) for i in range(30)]
    assert _build(rows, training_field_ids=["other"]).leakage_checks_passed is True
    assert _build(rows, training_field_ids=["f2"]).leakage_checks_passed is False


def test_field_diversity_requires_three_fields_and_no_dominant_field():
    two_fields = [_rec(i, field_id=f"f{i % 2}") for i in range(30)]
    assert _build(two_fields).metrics[0].field_diversity_passed is False
    # 3 fields but one holds 28 of 30 observations
    dominated = [_rec(i, field_id="big" if i < 28 else f"s{i}") for i in range(30)]
    assert _build(dominated).metrics[0].field_diversity_passed is False
    balanced = [_rec(i, field_id=f"f{i % 3}") for i in range(30)]
    assert _build(balanced).metrics[0].field_diversity_passed is True


def _learning_rows(ids):
    return [
        {
            "learning_id": lid,
            "eligible_for_training": True,
            "field_id": f"f{i % 5}",
            "source_profile_hash": "h",
            "outcome_id": f"o{i}",
        }
        for i, lid in enumerate(ids)
    ]


def _manifest(rows):
    return build_learning_manifest(
        tenant_id="t",
        name="n",
        version="1",
        learning_rows=rows,
        feature_schema_version="f1",
        target_schema_version="t1",
    )


def test_manifest_with_duplicate_learning_ids_is_not_eligible():
    m = _manifest(_learning_rows([f"l{i % 15}" for i in range(30)]))
    assert m.leakage_checks_passed is False
    assert m.eligible_for_training is False
    assert "leakage_checks_failed" in m.exclusion_reasons


def test_manifest_with_unique_ids_stays_eligible():
    m = _manifest(_learning_rows([f"l{i}" for i in range(30)]))
    assert m.leakage_checks_passed is True
    assert m.eligible_for_training is True


@pytest.mark.parametrize("flag", [True, False, "true", 1])
def test_excluded_owner_rows_do_not_supply_the_thirtieth_label(flag):
    rows = _learning_rows([f"l{i}" for i in range(30)])
    rows[-1].update(eligible_for_training=flag, exclusion_reasons=["verification_pair_missing"])
    manifest = _manifest(rows)
    assert not manifest.eligible_for_training
    assert manifest.excluded_learning_rows == {"l29": ["verification_pair_missing"]}
    assert "l29" not in manifest.source_learning_ids
    assert manifest.train_count + manifest.validation_count + manifest.test_count == 29


def test_excluded_rows_are_audited_but_not_part_of_the_training_set():
    rows = _learning_rows([f"l{i}" for i in range(31)])
    rows[-1]["eligible_for_training"] = False
    manifest = _manifest(rows)
    assert manifest.eligible_for_training
    assert manifest.excluded_learning_rows == {"l30": ["training_not_approved"]}
    assert manifest.dataset_hash == _manifest(rows[:-1]).dataset_hash


def test_repeated_id_cannot_be_both_eligible_and_excluded():
    rows = _learning_rows([f"l{i}" for i in range(30)])
    manifest = _manifest([*rows, dict(rows[-1], eligible_for_training=False)])
    assert not manifest.eligible_for_training
    assert "l29" not in manifest.source_learning_ids
    assert "l29" in manifest.excluded_learning_rows


def test_repeated_execution_cannot_count_as_independent_examples():
    rows = _learning_rows([f"l{i}" for i in range(30)])
    for i, row in enumerate(rows):
        row["execution_id"] = f"e{i}"
    rows[-1]["execution_id"] = rows[0]["execution_id"]
    assert not _manifest(rows).eligible_for_training


@pytest.mark.parametrize("ids", [None, [], [" "], [None], ["other", ""]])
def test_training_evidence_missing(ids):
    a = _build([_rec(i) for i in range(30)], training_field_ids=ids)
    assert not a.leakage_checks_passed
    assert a.leakage_status == "not_evaluated"
    assert "leakage_not_evaluated" in evaluate_promotion(a).reasons


def test_owner_spatial_run_replay(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("SAHOOL_SOIL_CV_DIR", str(tmp_path))
    rows = [_rec(i, pred=2.0 + (i % 3) * 0.1) for i in range(30)]
    assert (
        _build(rows, training_field_ids=["outside"], training_ids_trusted=False).leakage_status
        == "not_evaluated"
    )
    digest = _build(rows).spatial_input_sha256
    fields = sorted({r.field_id for r in rows})
    path = tmp_path / (digest + ".json")
    run = {
        "input_sha256": digest,
        "block_scheme": "synthetic-utm",
        "field_blocks": {f: f for f in fields},
        "folds": [
            {
                "fit_id": "fit-" + f,
                "held_out_fields": [f],
                "training_fields": [x for x in fields if x != f],
            }
            for f in fields
        ],
    }
    path.write_text(json.dumps(run))
    artifact = _build(rows[::-1])
    assert artifact.leakage_status == "passed"
    assert not evaluate_promotion(artifact).promotable
    assert not evaluate_promotion(artifact, owner_records=rows[:-1]).promotable
    tampered = artifact.model_copy(deep=True)
    tampered.metrics[0].mae = 0.1
    assert not evaluate_promotion(tampered, owner_records=rows).promotable
    assert evaluate_promotion(artifact, owner_records=rows).promotable
    assert not evaluate_promotion(_build(rows + rows)).promotable
    rows[0].measurements[0].predicted_value += 0.001
    assert not evaluate_promotion(_build(rows)).promotable
    rows[0].measurements[0].predicted_value = 2.0
    run["field_blocks"]["f1"] = "f0"
    path.write_text(json.dumps(run))
    assert not evaluate_promotion(artifact, owner_records=rows).promotable
    assert _build(rows).leakage_status == "failed"
    run["field_blocks"]["f1"] = "f1"
    run["folds"].pop()
    path.write_text(json.dumps(run))
    assert _build(rows).leakage_status == "failed"
    path.unlink()
    assert not evaluate_promotion(artifact, owner_records=rows).promotable
