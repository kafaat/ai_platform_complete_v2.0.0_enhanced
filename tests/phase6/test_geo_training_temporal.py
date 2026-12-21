"""Temporal-leakage guards for the Geo-ML seasonal training dataset.

Each test pins one point-in-time rule of ``shared.feature_store.geo_training``:
the holdout cutoff is the EARLIEST test prediction, a label published after the
snapshot ``as_of`` is refused, and a prediction made after its own label was
observed is refused.
"""

from dataclasses import replace
from datetime import datetime

import pytest

from shared.feature_store.geo_training import TrainingSample, build_geo_training_dataset

pytestmark = pytest.mark.unit

AS_OF = "2026-10-10T00:00:00Z"
OPTIONS = {
    "tenant_id": "farm-tenant",
    "feature_set_id": "yield-features:v1",
    "target": "yield_t_ha",
    "holdout_season": "autumn",
    "as_of": AS_OF,
    "data_kind": "synthetic",
}


def _sample(
    sample_id,
    field_id,
    season_id,
    latitude,
    *,
    day,
    observed_at=None,
    available_at=None,
    prediction_at=None,
):
    """One sample whose features are known on ``day`` before a 12:00 prediction.

    Fields sit a full degree of latitude apart, far outside any spatial buffer,
    so only the temporal rules can move a row out of training.
    """
    sources = tuple(
        {
            "tenant_id": "farm-tenant",
            "entity_id": field_id,
            "source_version": source,
            "event_time": f"{day}T08:00:00Z",
            "available_at": f"{day}T09:00:00Z",
            "ingested_at": f"{day}T10:00:00Z",
            "features": values,
        }
        for source, values in (("raster:v4", {"ndvi": 0.3}), ("soil:v2", {"clay_pct": 22}))
    )
    return TrainingSample(
        sample_id,
        field_id,
        season_id,
        latitude,
        44.1,
        25,
        prediction_at or f"{day}T12:00:00Z",
        4.5,
        observed_at or f"{day}T18:00:00Z",
        available_at or f"{day}T20:00:00Z",
        "yield-survey:v1",
        sources,
    )


def _baseline():
    """An early training row and a holdout row that are both valid."""
    return [
        _sample("train-early", "field-early", "spring", 10.0, day="2026-06-01"),
        _sample("test-a", "field-a", "autumn", 20.0, day="2026-10-01"),
    ]


# Gap 1: ``first_test`` must be the earliest holdout prediction (min, not max).


def test_label_published_between_two_holdout_predictions_is_excluded_from_training():
    # Two holdout rows predict at different times. The later one sorts FIRST by
    # sample_id, so neither "take the first row" nor "take the max" gives the
    # earliest prediction by accident.
    samples = [
        _sample("train-early", "field-early", "spring", 10.0, day="2026-06-01"),
        _sample(
            "between",
            "field-between",
            "spring",
            30.0,
            day="2026-06-01",
            # Published after the first holdout prediction, before the second.
            available_at="2026-10-03T00:00:00Z",
        ),
        _sample("test-a-late", "field-a", "autumn", 20.0, day="2026-10-05"),
        _sample("test-b-early", "field-b", "autumn", 40.0, day="2026-10-01"),
    ]
    result = build_geo_training_dataset(samples, **OPTIONS)
    split = result["manifest"]["split"]

    assert split["first_test_prediction_at"] == "2026-10-01T12:00:00+00:00"
    assert sorted(r["prediction_at"] for r in result["test"]) == [
        "2026-10-01T12:00:00+00:00",
        "2026-10-05T12:00:00+00:00",
    ]
    assert split["excluded"] == {"between": "label_not_known_before_holdout"}
    assert split["train"] == ["train-early"]
    assert "between" not in {r["sample_id"] for r in result["train"]}


def test_label_published_exactly_at_the_first_holdout_prediction_is_excluded():
    samples = [
        *_baseline(),
        _sample(
            "at-cutoff",
            "field-cutoff",
            "spring",
            30.0,
            day="2026-06-01",
            available_at="2026-10-01T12:00:00Z",
        ),
        _sample("test-b-late", "field-b", "autumn", 40.0, day="2026-10-05"),
    ]
    split = build_geo_training_dataset(samples, **OPTIONS)["manifest"]["split"]
    assert split["excluded"] == {"at-cutoff": "label_not_known_before_holdout"}
    assert split["train"] == ["train-early"]


# Gap 2: a label must be available at or before the snapshot ``as_of``.


def test_label_available_after_as_of_is_refused():
    samples = [
        *_baseline(),
        _sample(
            "future-label",
            "field-future",
            "spring",
            30.0,
            day="2026-06-01",
            available_at="2026-10-10T00:00:01Z",
        ),
    ]
    with pytest.raises(ValueError, match="sample future-label: invalid prediction or label"):
        build_geo_training_dataset(samples, **OPTIONS)


def test_holdout_label_available_after_as_of_is_refused():
    # The rule must hold for test rows too: no exclusion rule would catch it there.
    samples = [
        *_baseline(),
        _sample(
            "test-future",
            "field-b",
            "autumn",
            40.0,
            day="2026-10-05",
            available_at="2026-10-11T00:00:00Z",
        ),
    ]
    with pytest.raises(ValueError, match="sample test-future: invalid prediction or label"):
        build_geo_training_dataset(samples, **OPTIONS)


def test_label_available_exactly_at_as_of_is_accepted():
    # Control: the refusal above is about ``as_of``, not about a late label as such.
    samples = [
        *_baseline(),
        _sample(
            "test-at-as-of",
            "field-b",
            "autumn",
            40.0,
            day="2026-10-05",
            available_at=AS_OF,
        ),
    ]
    result = build_geo_training_dataset(samples, **OPTIONS)
    assert result["manifest"]["split"]["test"] == ["test-a", "test-at-as-of"]


# Gap 3: a prediction must be made at or before its label was observed.


@pytest.mark.parametrize("sample_id", ["train-early", "test-a"])
def test_prediction_after_its_label_observation_is_refused(sample_id):
    samples = _baseline()
    index = [s.sample_id for s in samples].index(sample_id)
    day = "2026-06-01" if sample_id == "train-early" else "2026-10-01"
    # Features are still known before the prediction; only the label precedes it.
    samples[index] = _sample(
        sample_id,
        samples[index].field_id,
        samples[index].season_id,
        samples[index].latitude,
        day=day,
        prediction_at=f"{day}T12:00:00Z",
        observed_at=f"{day}T11:59:59Z",
        available_at=f"{day}T20:00:00Z",
    )
    with pytest.raises(ValueError, match=f"sample {sample_id}: invalid prediction or label"):
        build_geo_training_dataset(samples, **OPTIONS)


def test_prediction_at_the_moment_of_observation_is_accepted():
    # Control: the boundary is inclusive, so the refusal above is about order.
    samples = _baseline()
    samples[0] = _sample(
        "train-early",
        "field-early",
        "spring",
        10.0,
        day="2026-06-01",
        observed_at="2026-06-01T12:00:00Z",
    )
    split = build_geo_training_dataset(samples, **OPTIONS)["manifest"]["split"]
    assert split["train"] == ["train-early"]


# A3-a round 2: the cut compares instants, not days or wall clocks.


@pytest.mark.parametrize(
    ("label_available_at", "in_train"),
    [
        # Same calendar day as the first holdout prediction (10-01T06Z), after it.
        ("2026-10-01T12:00:00Z", False),
        # Same calendar day, before it.
        ("2026-10-01T04:00:00Z", True),
    ],
)
def test_holdout_cut_compares_instants_not_calendar_days(label_available_at, in_train):
    samples = [
        _sample("train-early", "field-early", "spring", 10.0, day="2026-06-01"),
        _sample(
            "same-day",
            "field-same-day",
            "spring",
            30.0,
            day="2026-06-01",
            available_at=label_available_at,
        ),
        _sample(
            "test-a",
            "field-a",
            "autumn",
            20.0,
            day="2026-10-01",
            prediction_at="2026-10-01T06:00:00Z",
            observed_at="2026-10-01T18:00:00Z",
        ),
    ]
    # Features of the holdout row are known at 08:00-10:00, after a 06:00 prediction;
    # move them to the previous day so only the label decides.
    samples[2] = replace(
        samples[2],
        feature_rows=tuple(
            source
            | {
                "event_time": "2026-09-30T08:00:00Z",
                "available_at": "2026-09-30T09:00:00Z",
                "ingested_at": "2026-09-30T10:00:00Z",
            }
            for source in samples[2].feature_rows
        ),
    )
    split = build_geo_training_dataset(samples, **OPTIONS)["manifest"]["split"]
    assert split["first_test_prediction_at"] == "2026-10-01T06:00:00+00:00"
    if in_train:
        assert split["train"] == ["same-day", "train-early"]
        assert split["excluded"] == {}
    else:
        assert split["train"] == ["train-early"]
        assert split["excluded"] == {"same-day": "label_not_known_before_holdout"}


@pytest.mark.parametrize(
    ("field", "naive", "reason"),
    [
        ("prediction_at", "2026-06-01T12:00:00", "invalid prediction or label chronology"),
        ("prediction_at", datetime(2026, 6, 1, 12), "invalid prediction or label chronology"),
        ("label_observed_at", "2026-06-01T18:00:00", "invalid prediction or label chronology"),
        ("label_available_at", "2026-06-01T20:00:00", "invalid prediction or label chronology"),
        ("event_time", "2026-06-01T08:00:00", "naive_timestamp"),
        ("available_at", "2026-06-01T09:00:00", "naive_timestamp"),
        ("ingested_at", "2026-06-01T10:00:00", "naive_timestamp"),
    ],
)
def test_naive_timestamps_are_refused_not_read_as_utc(field, naive, reason):
    samples = _baseline()
    one = samples[0]
    if field in ("event_time", "available_at", "ingested_at"):
        rows = (one.feature_rows[0] | {field: naive}, *one.feature_rows[1:])
        samples[0] = replace(one, feature_rows=rows)
    else:
        samples[0] = replace(one, **{field: naive})
    with pytest.raises(ValueError, match=f"sample train-early: {reason}"):
        build_geo_training_dataset(samples, **OPTIONS)


def test_naive_as_of_is_refused():
    with pytest.raises(ValueError, match="aware as_of required"):
        build_geo_training_dataset(_baseline(), **OPTIONS | {"as_of": "2026-10-10T00:00:00"})


@pytest.mark.parametrize(
    ("label_available_at", "in_train"),
    [
        # Wall clock 14:00 reads as after the 12:00Z cut; the instant is 11:00Z, before it.
        ("2026-10-01T14:00:00+03:00", True),
        # Wall clock 10:00 reads as before the cut; the instant is 13:00Z, after it.
        ("2026-10-01T10:00:00-03:00", False),
    ],
)
def test_holdout_cut_follows_the_utc_instant_of_an_offset_timestamp(label_available_at, in_train):
    samples = [
        *_baseline(),
        _sample(
            "offset",
            "field-offset",
            "spring",
            30.0,
            day="2026-06-01",
            available_at=label_available_at,
        ),
    ]
    result = build_geo_training_dataset(samples, **OPTIONS)
    split = result["manifest"]["split"]
    assert split["first_test_prediction_at"] == "2026-10-01T12:00:00+00:00"
    if in_train:
        assert split["train"] == ["offset", "train-early"]
        row = next(r for r in result["train"] if r["sample_id"] == "offset")
        assert row["label_available_at"] == "2026-10-01T11:00:00+00:00"
    else:
        assert split["excluded"] == {"offset": "label_not_known_before_holdout"}


def test_label_available_before_it_was_observed_is_refused():
    samples = _baseline()
    samples[0] = _sample(
        "train-early",
        "field-early",
        "spring",
        10.0,
        day="2026-06-01",
        observed_at="2026-06-01T20:00:00Z",
        available_at="2026-06-01T19:59:59Z",
    )
    with pytest.raises(ValueError, match="sample train-early: invalid prediction or label"):
        build_geo_training_dataset(samples, **OPTIONS)
