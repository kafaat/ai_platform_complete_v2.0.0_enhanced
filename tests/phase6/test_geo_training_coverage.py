"""Coverage for Geo-ML W1 checks that weakened copies of the builder used to pass.

Each test pins one behaviour of ``shared/feature_store/geo_training.py`` that the
hospital and the lab showed was not covered after #1982: every holdout field is
reserved (G35), the buffer applies around every test sample (G36), a non-field
feature source is refused, and the lab's non-blocking gaps (text feature value,
bool label, padded identifiers, ``production_accepted``, the two fingerprints and
per-feature availability in provenance). Tests only; no behaviour is changed.
"""

import json
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from shared.feature_store.geo_training import TrainingSample, build_geo_training_dataset

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
REFUSED_INPUT = "invalid location, GPS accuracy or label"
REFUSED_IDENTITY = "missing sample or label identity"
REFUSED_FEATURE = "duplicate or invalid numeric feature"
REFUSED_SCOPE = "outside tenant or field scope"

OPTIONS = {
    "tenant_id": "farm-tenant",
    "feature_set_id": "yield-features:v1",
    "target": "yield_t_ha",
    "holdout_season": "autumn",
    "as_of": "2026-10-10T00:00:00Z",
    "data_kind": "synthetic",
}


def _source(field_id, date, source_version, features, **extra):
    return {
        "tenant_id": "farm-tenant",
        "entity_id": field_id,
        "source_version": source_version,
        "event_time": f"{date}-01T08:00:00Z",
        "available_at": f"{date}-01T09:00:00Z",
        "ingested_at": f"{date}-01T10:00:00Z",
        "features": features,
    } | extra


def _sample(sample_id, field_id, season_id, latitude, *, ndvi=0.3, sources=None):
    date = "2026-06" if season_id == "spring" else "2026-10"
    if sources is None:
        sources = (
            _source(field_id, date, "raster:v4", {"ndvi": ndvi}),
            _source(field_id, date, "soil:v2", {"clay_pct": 22}),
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


@pytest.fixture
def pair():
    return [
        _sample("train", "field-train", "spring", 15.0),
        _sample("test", "field-test", "autumn", 15.1),
    ]


# --- G35 and G36: every test sample, not only the first ------------------------------


@pytest.fixture
def two_holdouts():
    """Two holdout fields about 111 km apart; ``test-a`` sorts first, ``test-b`` second.

    ``hist-a`` and ``hist-b`` lie hundreds of kilometres from both test points, so only
    the field reservation can exclude them. ``near-a`` is about 220 m from ``test-a``
    and about 111 km from ``test-b``; ``near-b`` is the mirror. Only the buffer around
    the first test sample excludes ``near-a``, and only the one around the last
    excludes ``near-b``.
    """
    return [
        _sample("test-a", "field-a", "autumn", 15.0),
        _sample("test-b", "field-b", "autumn", 16.0),
        _sample("hist-a", "field-a", "spring", 12.0),
        _sample("hist-b", "field-b", "spring", 12.5),
        _sample("near-a", "field-near-a", "spring", 15.002),
        _sample("near-b", "field-near-b", "spring", 16.002),
        _sample("keep", "field-keep", "spring", 13.0),
    ]


def test_every_holdout_field_is_reserved_not_only_the_first(two_holdouts):
    """G35: the history of the second holdout field is excluded as ``held_out_field``."""
    result = build_geo_training_dataset(two_holdouts, **OPTIONS)
    split = result["manifest"]["split"]
    assert split["test"] == ["test-a", "test-b"]
    assert split["excluded"]["hist-a"] == "held_out_field"
    assert split["excluded"]["hist-b"] == "held_out_field"
    train_fields = {row["field_id"] for row in result["train"]}
    assert train_fields.isdisjoint({"field-a", "field-b"})


def test_spatial_buffer_applies_around_every_test_sample_not_only_the_first(two_holdouts):
    """G36: training points near the first AND the last test sample are both excluded."""
    result = build_geo_training_dataset(two_holdouts, **OPTIONS)
    split = result["manifest"]["split"]
    assert split["excluded"]["near-a"] == "spatial_buffer"
    assert split["excluded"]["near-b"] == "spatial_buffer"
    assert split["train"] == ["keep"]
    assert split["excluded"] == {
        "hist-a": "held_out_field",
        "hist-b": "held_out_field",
        "near-a": "spatial_buffer",
        "near-b": "spatial_buffer",
    }


@pytest.mark.parametrize(("moved_id", "freed_id"), [("test-a", "near-a"), ("test-b", "near-b")])
def test_spatial_buffer_releases_a_point_once_its_test_sample_moves_away(
    two_holdouts, moved_id, freed_id
):
    """Control for G36: each near point is excluded only because of its own test sample."""
    moved = [replace(s, latitude=10.0) if s.sample_id == moved_id else s for s in two_holdouts]
    split = build_geo_training_dataset(moved, **OPTIONS)["manifest"]["split"]
    assert split["train"] == sorted(["keep", freed_id])
    other = ({"near-a", "near-b"} - {freed_id}).pop()
    assert split["excluded"][other] == "spatial_buffer"


# --- feature source scope ------------------------------------------------------------


@pytest.mark.parametrize("entity_type", ["pixel", "zone", "Field", "FIELD", " field"])
def test_feature_source_of_a_non_field_entity_type_is_refused(pair, entity_type):
    """Only the exact entity type ``field`` is in scope; no case folding or trimming."""
    one = pair[0]
    scoped = one.feature_rows[0] | {"entity_type": entity_type}
    pair[0] = replace(one, feature_rows=(scoped, *one.feature_rows[1:]))
    with pytest.raises(ValueError, match=REFUSED_SCOPE):
        build_geo_training_dataset(pair, **OPTIONS)


def test_feature_source_with_explicit_field_entity_type_is_accepted(pair):
    one = pair[0]
    scoped = one.feature_rows[0] | {"entity_type": "field"}
    pair[0] = replace(one, feature_rows=(scoped, *one.feature_rows[1:]))
    result = build_geo_training_dataset(pair, **OPTIONS)
    assert result["manifest"]["split"]["train"] == ["train"]


# --- value types ---------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0.3", "high", True])
def test_non_numeric_feature_value_is_refused(pair, value):
    """A text (or bool) feature value is refused, not stored as a column value."""
    one = pair[0]
    date = "2026-06"
    sources = (_source("field-train", date, "raster:v4", {"ndvi": value}), one.feature_rows[1])
    pair[0] = replace(one, feature_rows=sources)
    with pytest.raises(ValueError, match=REFUSED_FEATURE):
        build_geo_training_dataset(pair, **OPTIONS)


@pytest.mark.parametrize("label", [True, False, "4.5"])
def test_bool_or_text_label_is_refused(pair, label):
    pair[0] = replace(pair[0], label=label)
    with pytest.raises(ValueError, match=REFUSED_INPUT):
        build_geo_training_dataset(pair, **OPTIONS)


@pytest.mark.parametrize("label", [4, 4.5, 0])
def test_int_or_float_label_is_accepted_unchanged(pair, label):
    pair[0] = replace(pair[0], label=label)
    result = build_geo_training_dataset(pair, **OPTIONS)
    assert result["train"][0]["label"] == label
    assert type(result["train"][0]["label"]) is type(label)


# --- identifiers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "attribute", ["sample_id", "field_id", "season_id", "label_source_version"]
)
@pytest.mark.parametrize("pad", [" {}", "{} ", "\t{}", "{}\n"])
def test_sample_identifier_with_surrounding_whitespace_is_refused(pair, attribute, pad):
    one = pair[0]
    padded = pad.format(getattr(one, attribute))
    pair[0] = replace(one, **{attribute: padded})
    if attribute == "field_id":
        # Keep the feature sources on the same (padded) entity so scope is not the reason.
        sources = tuple(row | {"entity_id": padded} for row in one.feature_rows)
        pair[0] = replace(pair[0], feature_rows=sources)
    with pytest.raises(ValueError, match=REFUSED_IDENTITY):
        build_geo_training_dataset(pair, **OPTIONS)


@pytest.mark.parametrize("option", ["tenant_id", "feature_set_id", "target", "holdout_season"])
def test_dataset_identifier_with_surrounding_whitespace_is_refused(pair, option):
    with pytest.raises(ValueError, match="explicit dataset identity"):
        build_geo_training_dataset(pair, **OPTIONS | {option: f" {OPTIONS[option]} "})


def test_feature_name_with_surrounding_whitespace_is_refused(pair):
    one = pair[0]
    sources = (_source("field-train", "2026-06", "raster:v4", {" ndvi": 0.3}), one.feature_rows[1])
    pair[0] = replace(one, feature_rows=sources)
    with pytest.raises(ValueError, match=REFUSED_FEATURE):
        build_geo_training_dataset(pair, **OPTIONS)


def test_identifier_with_inner_space_is_accepted_and_kept_verbatim():
    """Only leading or trailing whitespace is refused; an inner space is part of the id."""
    field = "north field 7"
    sources = (
        _source(field, "2026-06", "raster:v4", {"ndvi": 0.3}),
        _source(field, "2026-06", "soil:v2", {"clay_pct": 22}),
    )
    samples = [
        _sample("train sample 1", field, "spring", 15.0, sources=sources),
        _sample("test", "field-test", "autumn", 15.1),
    ]
    result = build_geo_training_dataset(samples, **OPTIONS)
    assert result["manifest"]["split"]["train"] == ["train sample 1"]
    assert result["train"][0]["field_id"] == field


# --- production_accepted -------------------------------------------------------------


def test_manifest_is_never_production_accepted(pair):
    manifest = build_geo_training_dataset(pair, **OPTIONS)["manifest"]
    assert manifest["production_accepted"] is False
    for data_kind in ("real", "synthetic"):
        other = build_geo_training_dataset(pair, **OPTIONS | {"data_kind": data_kind})
        assert other["manifest"]["production_accepted"] is False


def test_caller_cannot_set_production_accepted(pair):
    with pytest.raises(TypeError):
        build_geo_training_dataset(pair, **OPTIONS, production_accepted=True)


def test_cli_refuses_production_accepted_in_the_request(pair):
    payload = OPTIONS | {"production_accepted": True, "samples": list(map(asdict, pair))}
    done = subprocess.run(
        [sys.executable, "-m", "shared.feature_store.geo_training"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=REPO_ROOT,
        timeout=60,
        check=False,
    )
    assert done.returncode == 1
    assert done.stdout == ""
    assert "Traceback" not in done.stderr
    assert "Geo-ML training dataset refused" in done.stderr


# --- fingerprints change exactly when they should ------------------------------------


def _fingerprints(samples, **extra):
    manifest = build_geo_training_dataset(samples, **OPTIONS | extra)["manifest"]
    split = manifest["split"]
    return {
        "scope": split["sample_scope_sha256"],
        "split": manifest["split_sha256"],
        "rows": manifest["rows_sha256"],
        "dataset": manifest["dataset_sha256"],
    }


def _change(samples, sample_id, **fields):
    return [replace(s, **fields) if s.sample_id == sample_id else s for s in samples]


@pytest.mark.parametrize(
    ("sample_id", "fields"),
    [
        ("test", {"gps_accuracy_m": 26}),
        ("train", {"gps_accuracy_m": 30}),
        ("train", {"latitude": 14.99}),
        ("train", {"longitude": 44.2}),
        ("train", {"label_available_at": "2026-06-04T09:00:00Z"}),
        ("test", {"prediction_at": "2026-10-01T11:00:00Z"}),
    ],
)
def test_scope_and_split_fingerprints_change_with_each_scoped_input(pair, sample_id, fields):
    base = _fingerprints(pair)
    changed = _fingerprints(_change(pair, sample_id, **fields))
    assert changed["scope"] != base["scope"]
    assert changed["split"] != base["split"]
    assert changed["rows"] != base["rows"]
    assert changed["dataset"] != base["dataset"]


@pytest.mark.parametrize(
    "fields",
    [{"label": 5}, {"label_source_version": "yield-survey:v2"}],
)
def test_scope_and_split_fingerprints_ignore_label_content(pair, fields):
    base = _fingerprints(pair)
    changed = _fingerprints(_change(pair, "train", **fields))
    assert changed["scope"] == base["scope"]
    assert changed["split"] == base["split"]
    assert changed["rows"] != base["rows"]
    assert changed["dataset"] != base["dataset"]


def test_scope_and_split_fingerprints_ignore_feature_values(pair):
    base = _fingerprints(pair)
    changed = _fingerprints([_sample("train", "field-train", "spring", 15.0, ndvi=0.9), pair[1]])
    assert changed["scope"] == base["scope"]
    assert changed["split"] == base["split"]
    assert changed["rows"] != base["rows"]


def test_buffer_change_moves_the_split_fingerprint_but_not_the_scope(pair):
    base = _fingerprints(pair)
    changed = _fingerprints(pair, buffer_m=600)
    assert changed["scope"] == base["scope"]
    assert changed["split"] != base["split"]
    assert changed["rows"] == base["rows"]
    assert changed["dataset"] != base["dataset"]


# --- per-feature availability in provenance ------------------------------------------


def test_provenance_records_the_availability_of_each_feature(pair):
    date = "2026-06"
    multi = _source(
        "field-train",
        date,
        "raster:v4",
        {"ndvi": 0.3, "evi": 0.2},
        feature_available_at={"ndvi": f"{date}-01T08:30:00Z", "evi": f"{date}-01T09:45:00Z"},
    )
    del multi["available_at"]
    soil = _source("field-train", date, "soil:v2", {"clay_pct": 22})
    test = pair[1]
    test_multi = _source("field-test", "2026-10", "raster:v4", {"ndvi": 0.3, "evi": 0.2})
    pair[0] = replace(pair[0], feature_rows=(multi, soil))
    pair[1] = replace(test, feature_rows=(test_multi, test.feature_rows[1]))
    result = build_geo_training_dataset(pair, **OPTIONS)
    lineage = result["train"][0]["feature_provenance"]
    assert lineage == {
        "ndvi": {
            "event_time": "2026-06-01T08:00:00+00:00",
            "available_at": "2026-06-01T08:30:00+00:00",
            "ingested_at": "2026-06-01T10:00:00+00:00",
            "source_version": "raster:v4",
        },
        "evi": {
            "event_time": "2026-06-01T08:00:00+00:00",
            "available_at": "2026-06-01T09:45:00+00:00",
            "ingested_at": "2026-06-01T10:00:00+00:00",
            "source_version": "raster:v4",
        },
        "clay_pct": {
            "event_time": "2026-06-01T08:00:00+00:00",
            "available_at": "2026-06-01T09:00:00+00:00",
            "ingested_at": "2026-06-01T10:00:00+00:00",
            "source_version": "soil:v2",
        },
    }
    assert result["manifest"]["columns"] == ["clay_pct", "evi", "ndvi"]
