import json
from dataclasses import asdict, replace
from io import StringIO

import pytest

from shared.feature_store.geo_training import TrainingSample, build_geo_training_dataset, main

pytestmark = pytest.mark.unit


def _sample(sample_id, field_id, season_id, latitude):
    date = "2026-06" if season_id == "spring" else "2026-10"
    sources = tuple(
        {
            "tenant_id": "farm-tenant",
            "entity_id": field_id,
            "source_version": source,
            "event_time": f"{date}-01T08:00:00Z",
            "available_at": f"{date}-01T09:00:00Z",
            "ingested_at": f"{date}-01T10:00:00Z",
            "features": values,
        }
        for source, values in (
            ("raster:v4", {"ndvi": 0.3}),
            ("soil:v2", {"clay_pct": 22}),
            ("weather:v3", {"rain_mm": 3}),
        )
    )
    return TrainingSample(
        sample_id,
        field_id,
        season_id,
        latitude,
        44.1,
        25,
        f"{date}-01T12:00:00Z",
        4.5,
        f"{date}-03T08:00:00Z",
        f"{date}-03T09:00:00Z",
        "yield-survey:v1",
        sources,
    )


OPTIONS = {
    "tenant_id": "farm-tenant",
    "feature_set_id": "yield-features:v1",
    "target": "yield_t_ha",
    "holdout_season": "autumn",
    "as_of": "2026-10-10T00:00:00Z",
    "data_kind": "synthetic",
}


@pytest.fixture
def samples():
    return [
        _sample("train", "field-train", "spring", 15.0),
        _sample("same-field-history", "field-test", "spring", 14.0),
        _sample("in-buffer", "field-near", "spring", 15.105),
        _sample("test", "field-test", "autumn", 15.1),
        replace(
            _sample("late-label", "other", "spring", 15.2),
            label_available_at="2026-10-01T12:00:00Z",
        ),
    ]


def test_forward_holdout_excludes_field_history_late_labels_and_both_gps_radii(samples):
    result = build_geo_training_dataset(samples, **OPTIONS, buffer_m=530)
    split = result["manifest"]["split"]
    assert split["train"] == ["train"]
    assert split["test"] == ["test"]
    assert split["excluded"] == {
        "same-field-history": "held_out_field",
        "in-buffer": "spatial_buffer",
        "late-label": "label_not_known_before_holdout",
    }
    assert {r["field_id"] for r in result["train"]}.isdisjoint(
        r["field_id"] for r in result["test"]
    )
    assert result["manifest"]["columns"] == ["clay_pct", "ndvi", "rain_mm"]
    assert result["test"][0]["feature_provenance"]["rain_mm"]["source_version"] == "weather:v3"
    no_error_radii = [replace(row, gps_accuracy_m=0) for row in samples]
    control = build_geo_training_dataset(no_error_radii, **OPTIONS, buffer_m=530)
    assert control["manifest"]["split"]["train"] == ["in-buffer", "train"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            {
                "event_time": "2026-06-02T00:00:00Z",
                "available_at": "2026-06-02T01:00:00Z",
                "ingested_at": "2026-06-02T02:00:00Z",
            },
            "feature_not_available_at_prediction",
        ),
        ({"available_at": None}, "availability_missing"),
        ({"ingested_at": "2026-06-01T12:00:01Z"}, "feature_not_available_at_prediction"),
        ({"tenant_id": "another-tenant"}, "outside tenant or field scope"),
        ({"entity_id": "another-field"}, "outside tenant or field scope"),
        ({"prediction_at": "2026-06-02T00:00:00Z"}, "source prediction time mismatch"),
    ],
)
def test_point_in_time_rejects_bad_source_rows_instead_of_silently_excluding(
    samples, change, reason
):
    one = samples[0]
    samples[0] = replace(one, feature_rows=(one.feature_rows[0] | change, *one.feature_rows[1:]))
    with pytest.raises(ValueError, match=reason):
        build_geo_training_dataset(samples, **OPTIONS)


def test_manifest_is_order_invariant_and_fingerprints_content_separately(samples):
    first = build_geo_training_dataset(samples, **OPTIONS)
    permuted = [
        replace(row, feature_rows=tuple(reversed(row.feature_rows))) for row in reversed(samples)
    ]
    assert build_geo_training_dataset(permuted, **OPTIONS) == first
    samples[0] = replace(samples[0], label=5)
    changed = build_geo_training_dataset(samples, **OPTIONS)
    assert changed["manifest"]["split_sha256"] == first["manifest"]["split_sha256"]
    assert changed["manifest"]["dataset_sha256"] != first["manifest"]["dataset_sha256"]


def test_empty_training_partition_fails_closed(samples):
    with pytest.raises(ValueError, match="no training samples"):
        build_geo_training_dataset(samples[1:], **OPTIONS, buffer_m=530)


def test_cli_exports_the_same_manifest_and_rows(samples, monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.stdin", StringIO(json.dumps(OPTIONS | {"samples": list(map(asdict, samples))}))
    )
    main()
    assert json.loads(capsys.readouterr().out) == build_geo_training_dataset(samples, **OPTIONS)


def test_image_index_requires_current_scoped_grants_on_each_build(samples):
    from hashlib import sha256

    from shared.feature_store.geo_training import build_image_training_index

    overrides = {}

    def lookup(**scope):
        return {**scope, "event_id": "grant-" + scope["sample_id"], "action": "grant", **overrides}

    digests = {k: sha256(k.encode()).hexdigest() for k in ("train", "test")}

    def build():
        return build_image_training_index(
            samples, image_digests=digests, current_grant=lookup, buffer_m=530, **OPTIONS
        )["manifest"]

    manifest = build()
    assert set(manifest["images"]) == {"train", "test"} and not manifest["production_accepted"]
    assert manifest["dataset_sha256"] == build()["dataset_sha256"]
    for key in (
        "tenant_id",
        "field_id",
        "season_id",
        "purpose",
        "sample_id",
        "photo_sha256",
        "action",
        "event_id",
    ):
        overrides.clear()
        overrides[key] = {"action": "revoke", "event_id": ""}.get(key, "other")
        with pytest.raises(ValueError, match="consent"):
            build()
    overrides.clear()
    digests["train"] = digests["test"]
    with pytest.raises(ValueError, match="duplicate"):
        build()


def test_image_index_rejects_incomplete_or_extra_image_scope(samples):
    from hashlib import sha256

    from shared.feature_store.geo_training import build_image_training_index

    def lookup(**scope):
        pytest.fail("invalid scope must be rejected before consent lookup")

    digests = {k: sha256(k.encode()).hexdigest() for k in ("train", "test", "extra")}
    for invalid in ({"train": digests["train"]}, digests):
        with pytest.raises(ValueError, match="image scope mismatch"):
            build_image_training_index(
                samples, image_digests=invalid, current_grant=lookup, buffer_m=530, **OPTIONS
            )
