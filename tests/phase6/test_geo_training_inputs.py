"""Input refusals and the spatial-buffer edge of the Geo-ML training dataset builder.

Each test pins one check in ``shared/feature_store/geo_training.py`` or
``shared/gis/spatial_buffer.py``: removing that check, or turning ``>=`` into ``>``,
makes at least one test here fail.
"""

import json
import math
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from shared.feature_store.geo_training import TrainingSample, build_geo_training_dataset
from shared.gis.spatial_buffer import distance_m

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
REFUSED_INPUT = "invalid location, GPS accuracy or label"


def _source(field_id, date, source_version, features):
    return {
        "tenant_id": "farm-tenant",
        "entity_id": field_id,
        "source_version": source_version,
        "event_time": f"{date}-01T08:00:00Z",
        "available_at": f"{date}-01T09:00:00Z",
        "ingested_at": f"{date}-01T10:00:00Z",
        "features": features,
    }


def _sample(sample_id, field_id, season_id, latitude, longitude=44.1, gps_accuracy_m=25):
    date = "2026-06" if season_id == "spring" else "2026-10"
    return TrainingSample(
        sample_id,
        field_id,
        season_id,
        latitude,
        longitude,
        gps_accuracy_m,
        f"{date}-01T12:00:00Z",
        4.5,
        f"{date}-03T08:00:00Z",
        f"{date}-03T09:00:00Z",
        "yield-survey:v1",
        (
            _source(field_id, date, "raster:v4", {"ndvi": 0.3}),
            _source(field_id, date, "soil:v2", {"clay_pct": 22}),
        ),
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
        _sample("test", "field-test", "autumn", 15.1),
    ]


# --- spatial buffer edge -------------------------------------------------------------


def test_point_at_exactly_the_buffer_distance_is_kept_for_training():
    """``outside_buffer`` keeps ``distance >= buffer + both radii``: the edge is outside."""
    train = _sample("edge", "field-edge", "spring", 15.0, gps_accuracy_m=0)
    test = _sample("test", "field-test", "autumn", 15.01, gps_accuracy_m=0)
    edge = distance_m([15.0, 44.1], [15.01, 44.1])
    assert edge > 0
    at_edge = build_geo_training_dataset([train, test], **OPTIONS, buffer_m=edge)
    assert at_edge["manifest"]["split"]["train"] == ["edge"]
    assert at_edge["manifest"]["split"]["excluded"] == {}
    # One representable step beyond the distance puts the same point inside the buffer.
    with pytest.raises(ValueError, match="no training samples"):
        build_geo_training_dataset(
            [train, test], **OPTIONS, buffer_m=math.nextafter(edge, math.inf)
        )


# --- dataset-level refusals ----------------------------------------------------------


def test_duplicate_sample_identity_is_refused(samples):
    duplicate = _sample("train", "field-other", "spring", 14.0)
    with pytest.raises(ValueError, match="duplicate sample identity"):
        build_geo_training_dataset([*samples, duplicate], **OPTIONS)


def test_inconsistent_feature_columns_are_refused(samples):
    one = samples[0]
    samples[0] = replace(one, feature_rows=one.feature_rows[:1])
    with pytest.raises(ValueError, match="inconsistent feature columns"):
        build_geo_training_dataset(samples, **OPTIONS)


def test_feature_name_repeated_across_sources_is_refused(samples):
    one = samples[0]
    repeated = _source("field-train", "2026-06", "raster:v5", {"ndvi": 0.4})
    samples[0] = replace(one, feature_rows=(*one.feature_rows, repeated))
    with pytest.raises(ValueError, match="duplicate or invalid numeric feature"):
        build_geo_training_dataset(samples, **OPTIONS)


def test_sample_without_feature_sources_is_refused(samples):
    samples[0] = replace(samples[0], feature_rows=())
    with pytest.raises(ValueError, match="missing feature sources"):
        build_geo_training_dataset(samples, **OPTIONS)


@pytest.mark.parametrize(
    "location",
    [
        {"latitude": 90.5},
        {"latitude": -90.5},
        {"longitude": 180.0},
        {"longitude": -180.5},
    ],
)
def test_latitude_or_longitude_out_of_range_is_refused(samples, location):
    samples[0] = replace(samples[0], **location)
    with pytest.raises(ValueError, match=REFUSED_INPUT):
        build_geo_training_dataset(samples, **OPTIONS)


@pytest.mark.parametrize(
    "location",
    [
        {"latitude": 90.0},
        {"latitude": -90.0},
        {"longitude": -180.0},
    ],
)
def test_latitude_or_longitude_on_the_inclusive_boundary_is_accepted(samples, location):
    samples[0] = replace(samples[0], **location)
    result = build_geo_training_dataset(samples, **OPTIONS)
    assert result["manifest"]["split"]["train"] == ["train"]
    assert result["manifest"]["split"]["excluded"] == {}
    expected = [location.get("latitude", 15.0), location.get("longitude", 44.1)]
    assert result["train"][0]["location"] == expected


def test_negative_gps_accuracy_is_refused(samples):
    samples[0] = replace(samples[0], gps_accuracy_m=-0.5)
    with pytest.raises(ValueError, match=REFUSED_INPUT):
        build_geo_training_dataset(samples, **OPTIONS)


@pytest.mark.parametrize("buffer_m", [0, -1, -0.5])
def test_non_positive_buffer_is_refused(samples, buffer_m):
    with pytest.raises(ValueError, match="positive buffer required"):
        build_geo_training_dataset(samples, **OPTIONS, buffer_m=buffer_m)


@pytest.mark.parametrize("data_kind", ["simulated", "", "Real"])
def test_invalid_data_kind_is_refused(samples, data_kind):
    with pytest.raises(ValueError, match="explicit real or synthetic dataset"):
        build_geo_training_dataset(samples, **OPTIONS | {"data_kind": data_kind})


# --- empty holdout and missing cutoff ------------------------------------------------


def test_empty_holdout_season_is_refused(samples):
    with pytest.raises(ValueError, match="holdout season has no test samples"):
        build_geo_training_dataset(samples, **OPTIONS | {"holdout_season": "winter"})


def test_cli_refuses_an_empty_holdout_season_with_exit_1_and_no_traceback(samples):
    payload = OPTIONS | {"holdout_season": "winter", "samples": list(map(asdict, samples))}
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
    assert "Geo-ML training dataset refused: holdout season has no test samples" in done.stderr


@pytest.mark.parametrize("as_of", ["2026-10-10T00:00:00", "not-a-time", None])
def test_naive_or_missing_as_of_is_refused(samples, as_of):
    with pytest.raises(ValueError, match="aware as_of required"):
        build_geo_training_dataset(samples, **OPTIONS | {"as_of": as_of})
