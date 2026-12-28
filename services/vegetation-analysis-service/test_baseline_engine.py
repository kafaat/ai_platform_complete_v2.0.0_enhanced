from baseline_engine import build_baselines


def _entry(ref, date, value, stage=None):
    return {
        "observation_ref": ref,
        "acquired_at": date,
        "indicator": {"code": "ndvi"},
        "summary": {"kind": "continuous", "mean": value},
        "observation_quality": {
            "gate_status": "passed",
            "valid_pixel_ratio": "0.9",
            "field_coverage_ratio": "0.9",
            "field_cloud_ratio": "0.1",
            "policy": {"use_case": "anomaly_detection", "policy_version": "2.0.0"},
        },
        "stage": stage,
    }


def test_previous_robust_and_stage_baselines():
    entries = [
        _entry("urn:sahool:observation:obs_a", "2026-06-01T00:00:00Z", "0.40"),
        _entry("urn:sahool:observation:obs_b", "2026-06-10T00:00:00Z", "0.50"),
        _entry("urn:sahool:observation:obs_c", "2026-06-20T00:00:00Z", "0.45"),
        _entry("urn:sahool:observation:obs_d", "2026-07-01T00:00:00Z", "0.60"),
    ]
    stages = {
        "urn:sahool:observation:obs_a": "vegetative",
        "urn:sahool:observation:obs_c": "vegetative",
    }
    result = build_baselines(
        field_id="fld_demo",
        indicator="ndvi",
        entries=entries,
        stage_by_observation=stages,
        current_stage="vegetative",
    )
    assert [item.baseline_type for item in result] == [
        "previous_valid",
        "historical_robust_median",
        "same_phenological_stage",
    ]
    assert str(result[0].expected_value) == "0.45"
    assert result[2].sample_size == 2


def test_the_usual_value_is_of_the_twelve_images_before():
    """An older image than those does not change what a field is compared with."""
    values = ["0.90"] * 2 + ["0.40"] * 6 + ["0.60"] * 6 + ["0.55"]
    entries = [
        _entry(f"urn:sahool:observation:obs_{day:02}", f"2026-06-{day:02}T00:00:00Z", value)
        for day, value in enumerate(values, 1)
    ]
    result = build_baselines(field_id="fld_demo", indicator="ndvi", entries=entries)
    usual = next(item for item in result if item.baseline_type == "historical_robust_median")
    assert (usual.sample_size, float(usual.expected_value)) == (12, 0.5)


def test_baseline_requires_history():
    assert (
        build_baselines(
            field_id="fld_demo",
            indicator="ndvi",
            entries=[_entry("urn:sahool:observation:obs_a", "2026-07-01T00:00:00Z", "0.60")],
        )
        == []
    )


def _versioned(ref, date, value, algorithm_ref=None, qa=None):
    entry = _entry(ref, date, value)
    entry["indicator"]["algorithm_ref"] = algorithm_ref
    if qa is not None:
        entry["lineage"] = {"raster_provenance": {"algorithm_version": "a1", "qa_mask_version": qa}}
    return entry


def test_processing_revision_change_is_not_compared():
    # RS-F05: a series spanning an algorithm or QA revision is split, never compared.
    by_algorithm = [
        _versioned("urn:sahool:observation:obs_a", "2026-06-01T00:00:00Z", "0.60", "alg/1"),
        _versioned("urn:sahool:observation:obs_b", "2026-06-10T00:00:00Z", "0.42", "alg/2"),
    ]
    by_qa = [
        _versioned("urn:sahool:observation:obs_a", "2026-06-01T00:00:00Z", "0.60", qa="scl/1"),
        _versioned("urn:sahool:observation:obs_b", "2026-06-10T00:00:00Z", "0.42", qa="scl/2"),
    ]
    for entries in (by_algorithm, by_qa):
        assert build_baselines(field_id="fld_demo", indicator="ndvi", entries=entries) == []


def test_same_processing_revision_is_compared():
    entries = [
        _versioned("urn:sahool:observation:obs_a", "2026-06-01T00:00:00Z", "0.60", "alg/2", "q"),
        _versioned("urn:sahool:observation:obs_b", "2026-06-10T00:00:00Z", "0.42", "alg/2", "q"),
    ]
    result = build_baselines(field_id="fld_demo", indicator="ndvi", entries=entries)
    assert [item.baseline_type for item in result] == [
        "previous_valid",
        "historical_robust_median",
    ]
