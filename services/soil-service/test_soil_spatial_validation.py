"""Spatial calibration is opt-in and bound to the exact owner measurements."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, call

import main
import p4_store
import pytest
from fastapi.testclient import TestClient
from p5_certification import build_calibration, evaluate_promotion
from spatial_validation import MAX_SAMPLES, MODEL

from shared.contracts.soil.p5 import FieldValidationRecord, RegionalCalibrationArtifact

pytestmark = pytest.mark.unit
TENANT = "aaaaaaaa-0000-4000-8000-00000000000a"
TOKEN = "spatial-calibration-fixture"
BUILD_URL = "/v1/soil/calibrations/build"


def _rows(tenant_id="t"):
    return [
        FieldValidationRecord(
            validation_id=f"v{i}",
            field_id=f"f{i}",
            tenant_id=tenant_id,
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


@pytest.fixture
def spatial_http(monkeypatch):
    pool = object()
    records = {row.validation_id: row.model_dump(mode="json") for row in _rows(TENANT)}

    def read_validation(connection, *, validation_id, tenant_id):
        assert connection is pool and tenant_id == TENANT
        return records.get(validation_id)

    read = AsyncMock(side_effect=read_validation)
    save = AsyncMock(side_effect=lambda _, **kwargs: kwargs["payload"])
    owner = AsyncMock(return_value=TENANT)
    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "_pool", pool)
    monkeypatch.setattr(main, "_field_owner", owner)
    monkeypatch.setattr(p4_store, "get_field_validation", read)
    monkeypatch.setattr(p4_store, "save", save)
    # Exercise the real app and builders without starting external connections.
    client = TestClient(main.app, headers={"X-Agent-Token": TOKEN, "X-Tenant-Id": TENANT})
    try:
        yield client, records, read, save, owner
    finally:
        client.close()


def _spatial_payload(records):
    return {
        "validations": list(records.values()),
        "governorate": "Al Jawf",
        "product_type": "salinity",
        "dataset_version": "wheat-salinity-2026",
        "model_version": MODEL,
    }


@pytest.mark.parametrize(
    ("validations", "detail"),
    [
        ({"values": []}, "invalid validation references"),
        ([{}], "invalid validation references"),
        ([None] * (MAX_SAMPLES + 1), "too many spatial samples"),
    ],
)
def test_spatial_build_checks_references_before_loading_owner_rows(
    spatial_http, validations, detail
):
    client, records, read, save, _ = spatial_http
    payload = {**_spatial_payload(records), "validations": validations}
    response = client.post(BUILD_URL, json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail
    read.assert_not_awaited()
    save.assert_not_awaited()


def test_spatial_build_refuses_evidence_without_enough_sites(spatial_http):
    client, records, read, save, _ = spatial_http
    payload = {**_spatial_payload(records), "validations": [records["v0"]]}
    response = client.post(BUILD_URL, json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "invalid calibration inputs or spatial evidence"
    read.assert_awaited_once_with(main._pool, validation_id="v0", tenant_id=TENANT)
    save.assert_not_awaited()


@pytest.mark.parametrize(
    ("source_state", "status", "detail"),
    [
        ("complete", 200, None),
        ("missing", 503, "stored spatial evidence unavailable"),
        ("wrong_identity", 503, "stored spatial evidence mismatch"),
        ("unverified_owner", 403, "field ownership unverified"),
        ("out_of_bounds", 503, "stored spatial evidence invalid"),
    ],
)
def test_spatial_evaluation_replays_persisted_validations(
    spatial_http, monkeypatch, source_state, status, detail
):
    client, records, read, save, owner = spatial_http
    build = client.post(BUILD_URL, json=_spatial_payload(records))
    assert build.status_code == 201, build.text
    artifact = build.json()
    assert artifact["source_validation_ids"] == sorted(records)
    assert artifact["spatial_evidence"]["model"] == MODEL
    save.assert_awaited_once()
    assert save.call_args.kwargs["payload"] == artifact

    if source_state == "missing":
        del records["v0"]
    elif source_state == "wrong_identity":
        records["v0"]["validation_id"] = "replacement"
    elif source_state == "unverified_owner":
        owner.return_value = None
    elif source_state == "out_of_bounds":
        artifact["source_validation_ids"] = [f"v{i}" for i in range(MAX_SAMPLES + 1)]
    artifact_lookup = AsyncMock(return_value=artifact)
    monkeypatch.setattr(p4_store, "get_regional_calibration", artifact_lookup)
    read.reset_mock()

    calibration_id = artifact["calibration_id"]
    response = client.post(f"/v1/soil/calibrations/{calibration_id}/evaluate", json=artifact)
    assert response.status_code == status, response.text
    artifact_lookup.assert_awaited_once_with(
        main._pool, calibration_id=calibration_id, tenant_id=TENANT
    )
    if detail is not None:
        assert response.json()["detail"] == detail
    else:
        assert response.json()["promotable"] is True
        assert response.json()["evaluated_metrics"][0]["metric"]["spatial_cv"] is True
        assert read.await_args_list == [
            call(main._pool, validation_id=validation_id, tenant_id=TENANT)
            for validation_id in artifact["source_validation_ids"]
        ]
    if source_state == "out_of_bounds":
        read.assert_not_awaited()
