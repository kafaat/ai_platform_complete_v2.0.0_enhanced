"""GEO-02/04: use the raster kernel, including its non-default thresholds."""

import importlib.util
from pathlib import Path

import pytest

from shared.field_change_summary import (
    InsufficientObservations,
    image_identity,
    mapped_ndvi_evidence,
    summarize_field_change,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def pair():
    path = Path(__file__).resolve().parents[1] / "services/raster-service/change_detection.py"
    spec = importlib.util.spec_from_file_location("geo02_kernel", path)
    kernel = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kernel)

    def build(after=0.55, **options):
        start, end = "2026-03-01", "2026-03-08"
        summary = summarize_field_change(
            [
                {"date": start, "mean": 0.6, "cloud_pct": 5, "scene_id": "a", "source_uri": "a"},
                {"date": end, "mean": after, "cloud_pct": 4, "scene_id": "b", "source_uri": "b"},
            ],
            field_id="f",
            tenant_id="t",
        )
        result = kernel.detect_change(
            [[0.6, 0.6], [0.6, None]], [[after, after], [after, after]], index="ndvi", **options
        )
        result.update(
            field_id="f",
            date_a=start,
            date_b=end,
            available=True,
            real_data=True,
            image_sha256=[summary[side]["image_sha256"] for side in ("from", "to")],
            grid_identity={
                "crs": "EPSG:32638",
                "geometry_revision": 9,
                "rows": 2,
                "cols": 2,
                "transform": [10, 0, 400000, 0, -10, 1600000],
            },
        )
        return summary, result

    return build


def test_mean_declines_but_no_common_cell_crosses_spatial_threshold(pair):
    summary, result = pair()
    assert summary["direction"] == "declining"
    assert summary["temporal_stable_band"] == 0.02
    mapped = mapped_ndvi_evidence(summary, result)
    assert mapped["thresholds"] == {"slight": 0.1, "severe": 0.2}
    assert mapped["common_valid_cells"] == 3 and mapped["coverage_pct"] == 75
    assert mapped["declining_cells"] == 0
    assert mapped["comparison"]["status"] == "observation_only"
    assert mapped["comparison"]["reason_codes"] == ["comparison_evidence_missing"]
    for phrase in ("انخفض", "0.05", "0.02", "0.1", "لم تبلغ", "غير مؤكدة"):
        assert phrase in mapped["note_ar"]


@pytest.mark.parametrize(
    "after,direction", [(0.58, "stable"), (0.62, "stable"), (0.65, "improving")]
)
def test_custom_threshold_and_mean_band_boundary(pair, after, direction):
    summary, result = pair(after, slight_threshold=0.015, severe_threshold=0.5)
    assert summary["direction"] == direction
    mapped = mapped_ndvi_evidence(summary, result)
    assert "0.015" in mapped["note_ar"]
    assert mapped["declining_cells"] == (3 if after < 0.6 else 0)


@pytest.fixture
def reviewed(pair):
    evidence = dict(
        evidence_id="pair-23",
        registration_rmse_px=0.1,
        phenology_comparable=True,
        sensor_before="S2",
        sensor_after="S2",
        baseline_before="B",
        baseline_after="B",
        processing_level_before="L2A",
        processing_level_after="L2A",
    )
    summary, result = pair(comparison_evidence=evidence)
    result["comparison"]["pair_sha256"] = "ab" * 32
    return summary, result


def test_comparable_pair_retains_reference_without_free_text_or_cause(reviewed):
    summary, result = reviewed
    result["comparison"]["reported_evidence"]["untrusted"] = "LEAK"
    mapped = mapped_ndvi_evidence(summary, result)
    comparison = mapped["comparison"]
    assert comparison["status"] == "reported_comparable"
    assert comparison["evidence_id"] == "pair-23"
    assert comparison["pair_sha256"] == "ab" * 32
    assert comparison["registration_rmse_px"] == 0.1
    assert comparison["common_valid_fraction"] == 0.75
    assert mapped["scope"] == "observation_only" and mapped["cause_established"] is False
    assert "LEAK" not in str(mapped)


def test_a_map_that_does_not_name_its_images_is_no_reviewed_comparison(reviewed):
    summary, result = reviewed
    del result["image_sha256"]
    mapped = mapped_ndvi_evidence(summary, result)
    assert mapped["comparison"]["status"] == "observation_only"
    assert mapped["comparison"]["reason_codes"] == ["image_identity_missing"]
    assert "غير مؤكدة" in mapped["note_ar"]


def test_an_image_named_only_in_the_summary_or_only_in_the_map_is_not_compared(reviewed):
    """One day without a stored identity on both sides: nothing says the images are the same."""
    summary, result = reviewed
    summary["from"]["image_sha256"] = result["image_sha256"][0] = None
    mapped = mapped_ndvi_evidence(summary, result)
    assert mapped["comparison"]["status"] == "observation_only"
    assert mapped["comparison"]["reason_codes"] == ["image_identity_missing"]


def test_an_image_has_an_identity_only_when_its_scene_file_and_mean_are_known():
    point = {"scene_id": "a", "source_uri": "s3://a", "mean": 1, "geometry_revision": 3}
    assert image_identity(point)
    # A whole mean is the same figure whether the answer wrote 1 or 1.0.
    assert image_identity(point) == image_identity({**point, "mean": 1.0})
    for missing in (
        {"scene_id": None},
        {"scene_id": ""},
        {"source_uri": None},
        {"mean": None},
        {"mean": float("nan")},
    ):
        assert image_identity({**point, **missing}) is None, missing


@pytest.mark.parametrize(
    "changes",
    [
        {"registration_rmse_px": 0.5},
        {"sensor_after": "S1"},
        {"baseline_after": "different"},
        {"processing_level_before": "L1"},
        {"phenology_comparable": False},
        {"sensor_before": "unknown", "sensor_after": "unknown"},
        {"evidence_id": "none"},
    ],
)
def test_positive_screen_cannot_contradict_its_evidence(reviewed, changes):
    summary, result = reviewed
    result["comparison"]["reported_evidence"].update(changes)
    with pytest.raises(InsufficientObservations):
        mapped_ndvi_evidence(summary, result)


def test_unreviewed_pair_keeps_its_digest_but_rejects_malformed_reference(pair):
    summary, result = pair()
    result["comparison"]["pair_sha256"] = "12" * 32
    assert mapped_ndvi_evidence(summary, result)["comparison"]["pair_sha256"] == "12" * 32
    result["comparison"]["pair_sha256"] = "12" * 31
    with pytest.raises(InsufficientObservations):
        mapped_ndvi_evidence(summary, result)


def test_unversioned_response_does_not_invent_thresholds_or_confirmation(pair):
    summary, result = pair()
    del result["comparison"], result["thresholds"]
    mapped = mapped_ndvi_evidence(summary, result)
    assert mapped["thresholds"] is None
    assert mapped["comparison"]["status"] == "observation_only"
    assert "غير مؤكدة" in mapped["note_ar"]


@pytest.mark.parametrize(
    "bad",
    [
        {"comparison": {"status": "reported_comparable", "reason_codes": []}},
        {"comparison": {"status": "observation_only", "reason_codes": ["say something"]}},
        {"thresholds": {"slight": True, "severe": 0.2}},
        {"thresholds": {"slight": 0.1, "severe": float("inf")}},
        {"thresholds": {"slight": 0.3, "severe": 0.2}},
        {"coverage_pct": 100.0},
    ],
)
def test_metadata_cannot_contradict_verified_cells_or_upgrade_observation(pair, bad):
    summary, result = pair()
    with pytest.raises(InsufficientObservations):
        mapped_ndvi_evidence(summary, result | bad)
