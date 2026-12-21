from datetime import UTC, datetime

import pytest
from p2_products import (
    build_bare_soil_composite,
    build_salinity_assessment,
    build_terrain_derivatives,
    build_texture_probability,
)

from shared.contracts.soil import (
    BareSoilCompositeRequest,
    BareSoilScene,
    SalinityAssessmentRequest,
    SalinityZoneEvidence,
    TerrainRequest,
    TextureFeatureVector,
    TextureProbabilityRequest,
)


def test_bare_soil_filters_and_normalizes():
    req = BareSoilCompositeRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        scenes=[
            BareSoilScene(
                scene_id="ok1",
                acquired_at=datetime.now(UTC),
                cloud_fraction=0.05,
                shadow_fraction=0.02,
                vegetation_fraction=0.1,
                bare_fraction=0.8,
                moisture_proxy=0.3,
                band_means={"red": 0.2, "nir": 0.3},
            ),
            BareSoilScene(
                scene_id="ok2",
                acquired_at=datetime.now(UTC),
                cloud_fraction=0.1,
                shadow_fraction=0.03,
                vegetation_fraction=0.15,
                bare_fraction=0.7,
                moisture_proxy=0.5,
                band_means={"red": 0.24, "nir": 0.31},
            ),
            BareSoilScene(
                scene_id="bad",
                acquired_at=datetime.now(UTC),
                cloud_fraction=0.8,
                shadow_fraction=0.0,
                vegetation_fraction=0.0,
                bare_fraction=0.8,
                moisture_proxy=0.2,
                band_means={"red": 0.5},
            ),
        ],
    )
    p = build_bare_soil_composite(req)
    assert p.selected_scene_ids == ["ok1", "ok2"]
    assert "bad" in p.rejected_scenes
    assert 0 < p.confidence_score <= 1


def test_bare_soil_fails_without_eligible_scene():
    req = BareSoilCompositeRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        scenes=[
            BareSoilScene(
                scene_id="x",
                acquired_at=datetime.now(UTC),
                cloud_fraction=0.9,
                shadow_fraction=0.2,
                vegetation_fraction=0.4,
                bare_fraction=0.1,
                moisture_proxy=0.2,
                band_means={"red": 0.2},
            )
        ],
    )
    with pytest.raises(ValueError, match="no_eligible"):
        build_bare_soil_composite(req)


def test_terrain_outputs_all_required_derivatives():
    dem = [[10, 11, 12, 13], [9, 10, 11, 12], [8, 9, 8, 11], [7, 8, 9, 10]]
    p = build_terrain_derivatives(
        TerrainRequest(
            tenant_id="t",
            field_id="f",
            geometry_hash="g",
            dem_version="glo30",
            cell_size_m=30,
            elevation_m=dem,
        )
    )
    required = {
        "slope_deg",
        "tpi",
        "local_wetness_proxy",
        "elevation_laplacian_per_m",
        "row_second_derivative_per_m",
        "higher_neighbor_count",
        "relative_elevation",
    }
    assert required == set(p.summaries)
    assert p.drainage_paths == []
    assert p.provenance["unavailable"]["wadi_distance_m"] == "no_wadi_geometry"
    assert p.provenance["unavailable"]["flow_accumulation"] == "no_flow_routing"
    assert sum(p.landform_counts.values()) == 4


def test_flat_terrain_does_not_identify_wadis_or_depressions():
    request = TerrainRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        dem_version="flat",
        cell_size_m=10,
        elevation_m=[[7] * 5 for _ in range(5)],
    )
    product = build_terrain_derivatives(request)
    assert product.summaries["higher_neighbor_count"]["max"] == 0
    assert product.summaries["slope_deg"]["max"] == 0
    assert product.depressions == product.drainage_paths == []
    assert "wadi_distance_m" not in product.summaries


def test_texture_is_modelled_and_spatial_cv_fail_closed_without_samples():
    req = TextureProbabilityRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        features=[
            TextureFeatureVector(
                zone_id="z1",
                bare_bands={"red": 0.2, "nir": 0.3, "swir1": 0.25, "swir2": 0.28},
                terrain={"twi": 7},
                soilgrids={"clay_pct": 35, "sand_pct": 40},
            )
        ],
    )
    p = build_texture_probability(req)
    z = p.zones[0]
    assert abs(z.estimated_clay_pct + z.estimated_sand_pct + z.estimated_silt_pct - 100) < 0.01
    assert p.spatial_cv["status"] == "insufficient_local_samples"
    assert p.provenance["evidence_class"] == "modelled"


def test_salinity_screening_blocks_high_risk_with_reported_lab_inputs():
    req = SalinityAssessmentRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        zones=[
            SalinityZoneEvidence(
                zone_id="screen",
                salinity_index=0.8,
                brightness=0.7,
                gypsum_index=0.2,
                carbonate_index=0.2,
                persistence=0.8,
                drainage_risk=0.8,
            ),
            SalinityZoneEvidence(
                zone_id="lab",
                salinity_index=0.8,
                brightness=0.7,
                gypsum_index=0.2,
                carbonate_index=0.2,
                persistence=0.8,
                drainage_risk=0.8,
                ec_lab_ds_m=6,
                esp_pct=18,
                sar=20,
                ecw_ds_m=2,
            ),
        ],
    )
    p = build_salinity_assessment(req)
    assert "gypsum_rate" in p.zones[0].blocked_use
    assert p.zones[1].evidence_level == "screening"
    assert "reclamation_execution" in p.zones[1].blocked_use
    assert "soil_ec_not_comparable_to_saturation_extract_25c" in p.zones[1].evidence_notes


def test_texture_uses_triangle_and_only_supported_evidence():
    from shared.contracts.soil.p2 import TextureCalibrationSample

    feature = TextureFeatureVector(
        zone_id="sample", bare_bands={}, soilgrids={"sand_pct": 40, "clay_pct": 20}
    )
    request = TextureProbabilityRequest(
        tenant_id="test",
        field_id="field",
        geometry_hash="hash",
        features=[
            feature,
            TextureFeatureVector(zone_id="unused", bare_bands={}, sentinel1={"vv": -11}),
        ],
    )
    base = build_texture_probability(request)
    calibration = TextureCalibrationSample(feature=feature, sand_pct=40, silt_pct=40, clay_pct=20)
    many = build_texture_probability(
        request.model_copy(update={"calibration_samples": [calibration] * 15})
    )
    assert [(z.zone_id, z.texture_class) for z in base.zones] == [("sample", "loam")]
    assert base.provenance["zones_without_usable_inputs"] == ["unused"]
    assert base.provenance["inputs"] == ["soilgrids"]
    assert many.spatial_cv["status"] == "not_evaluated"
    assert base.zones[0].uncertainty == many.zones[0].uncertainty


def test_clay_spatial_fit_holds_out_whole_blocks_and_buffers_neighbors():
    from shared.contracts.soil.p2 import TextureCalibrationSample

    def request(distance):
        samples = []
        for i in range(15):
            feature = TextureFeatureVector(
                zone_id=str(i), bare_bands={}, soilgrids={"clay_pct": 20, "sand_pct": 40}
            )
            shift = i // 3
            samples.append(
                TextureCalibrationSample(
                    feature=feature,
                    clay_pct=20 + shift,
                    sand_pct=40,
                    silt_pct=40 - shift,
                    easting_m=500000 + shift * distance + i % 3,
                    northing_m=1500000,
                )
            )
        return TextureProbabilityRequest(
            tenant_id="t",
            field_id="f",
            geometry_hash="g",
            validation_utm_epsg=32638,
            validation_block_m=1000,
            features=[samples[0].feature],
            calibration_samples=samples,
        )

    result = build_texture_probability(request(3000))
    assert result.zones[0].estimated_clay_pct == 20
    cv = result.spatial_cv
    assert cv["status"] == "evaluated"
    assert cv["metrics"]["baseline_mae"] == 2
    assert cv["metrics"]["mae"] == 1.5
    assert [f["clay_bias_correction"] for f in cv["fold_metrics"]] == [2.5, 2.25, 2, 1.75, 1.5]
    assert sum(f["test_n"] for f in cv["fold_metrics"]) == 15
    assert build_texture_probability(request(1000)).spatial_cv["fold_metrics"][2]["train_n"] == 6
    assert build_texture_probability(request(100)).spatial_cv["metrics"] == {}
    assert build_texture_probability(request(0)).spatial_cv["metrics"] == {}
    angular = request(3000)
    angular.validation_utm_epsg = 4326
    assert build_texture_probability(angular).spatial_cv["metrics"] == {}

    invalid = request(3000)
    invalid.calibration_samples[0].silt_pct += 2
    rejected = build_texture_probability(invalid).spatial_cv
    assert rejected["reason"] == "invalid_particle_fractions"
    assert rejected["metrics"] == {}

    # All five occupied blocks touch the centre. Holding it out leaves no
    # training observations after the one-block exclusion ring.
    buffered = request(3000)
    offsets = [(0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)]
    for i, sample in enumerate(buffered.calibration_samples):
        dx, dy = offsets[i // 3]
        sample.easting_m = 500000 + 1000 * dx + i % 3
        sample.northing_m = 1500000 + 1000 * dy
    unsupported = build_texture_probability(buffered).spatial_cv
    assert unsupported["reason"] == "insufficient_buffered_fold_support"
    assert unsupported["metrics"] == {}


def _clay_request(blocks, *, folds, epsg=32638, block_m=1000.0):
    """One sample group per entry: (block_x, block_y, count, estimated clay, observed clay)."""
    from shared.contracts.soil.p2 import TextureCalibrationSample

    samples = []
    for block_x, block_y, count, estimate, observed in blocks:
        for i in range(count):
            feature = TextureFeatureVector(
                zone_id=f"{block_x}-{block_y}-{i}",
                bare_bands={},
                soilgrids={"clay_pct": estimate, "sand_pct": 0},
            )
            samples.append(
                TextureCalibrationSample(
                    feature=feature,
                    clay_pct=observed,
                    sand_pct=0,
                    silt_pct=100 - observed,
                    easting_m=block_x * 1000 + i,
                    northing_m=block_y * 1000,
                )
            )
    return TextureProbabilityRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        validation_utm_epsg=epsg,
        validation_block_m=block_m,
        validation_folds=folds,
        features=[samples[0].feature],
        calibration_samples=samples,
    )


def _clay_cv(blocks, **kwargs):
    return build_texture_probability(_clay_request(blocks, **kwargs)).spatial_cv


# Three blocks far enough apart that no exclusion ring reaches another one.
_APART = [(500, 1500), (510, 1500), (520, 1500)]


def _apart(counts, estimate=20, observed=22):
    return [(x, y, n, estimate, observed) for (x, y), n in zip(_APART, counts, strict=True)]


def test_clay_fit_needs_three_samples_for_every_fold():
    # Lab receipt c11-1973-v1, S1: three folds need nine samples, eight are too few.
    assert _clay_cv(_apart([3, 3, 2]), folds=3)["status"] == "insufficient_local_samples"
    assert _clay_cv(_apart([3, 3, 3]), folds=3)["status"] == "evaluated"


def test_clay_fit_needs_three_held_out_samples_in_every_fold():
    # S8: the first fold holds out a block of two. Every other fold is well supported, so
    # the refusal can only come from the size of that held-out set.
    short = _clay_cv(_apart([2, 4, 4]), folds=3)
    assert short["reason"] == "insufficient_buffered_fold_support"
    assert short["metrics"] == {}
    assert _clay_cv(_apart([3, 4, 4]), folds=3)["status"] == "evaluated"


def test_clay_fit_needs_three_training_samples_in_every_fold():
    # S8: with two folds over four blocks the first fold holds out blocks one and three.
    # Block two touches block one and is excluded with it, so only the last block trains.
    def layout(last):
        return [
            (500, 1500, 3, 20, 22),
            (501, 1500, 3, 20, 22),
            (510, 1500, 3, 20, 22),
            (520, 1500, last, 20, 22),
        ]

    short = _clay_cv(layout(2), folds=2)
    assert short["reason"] == "insufficient_buffered_fold_support"
    assert short["metrics"] == {}
    full = _clay_cv(layout(3), folds=2)
    assert full["status"] == "evaluated"
    assert [f["train_n"] for f in full["fold_metrics"]] == [3, 3]


@pytest.mark.parametrize(
    ("epsg", "accepted"),
    [
        (32600, False),
        (32601, True),
        (32660, True),
        (32661, False),
        (32700, False),
        (32701, True),
        (32738, True),
        (32760, True),
        (32761, False),
        (None, False),
    ],
)
def test_clay_fit_accepts_only_utm_zones_of_either_hemisphere(epsg, accepted):
    # S2: the southern zones (EPSG 327xx) are valid grids too; nothing else is.
    cv = _clay_cv(_apart([3, 3, 3]), folds=3, epsg=epsg)
    if accepted:
        assert cv["status"] == "evaluated"
        assert cv["utm_epsg"] == epsg
    else:
        assert cv["reason"] == "utm_grid_required"
        assert cv["metrics"] == {}


def test_clay_fit_without_a_block_size_is_refused():
    # S11
    cv = _clay_cv(_apart([3, 3, 3]), folds=3, block_m=None)
    assert cv["reason"] == "utm_grid_required"
    assert cv["metrics"] == {}


def test_clay_fit_refuses_two_samples_at_one_location():
    # S3: a repeated location would put one site on both sides of a split.
    request = _clay_request(_apart([3, 3, 3]), folds=3)
    twin = request.calibration_samples[0]
    request.calibration_samples[1].easting_m = twin.easting_m
    request.calibration_samples[1].northing_m = twin.northing_m
    cv = build_texture_probability(request).spatial_cv
    assert cv["reason"] == "distinct_located_samples_with_estimates_required"
    assert cv["metrics"] == {}


@pytest.mark.parametrize("missing", ["easting_m", "northing_m"])
def test_clay_fit_refuses_a_sample_without_a_coordinate(missing):
    # Hospital verdict on PR 1976: without the check the block arithmetic meets None.
    request = _clay_request(_apart([3, 3, 3]), folds=3)
    setattr(request.calibration_samples[4], missing, None)
    cv = build_texture_probability(request).spatial_cv
    assert cv["reason"] == "distinct_located_samples_with_estimates_required"
    assert cv["metrics"] == {}


# One SoilGrids fraction alone. At 100 it already sums to 100, which is the only check a
# full set of three goes through (lab receipt 1976-v2, C14).
_ALONE = [{"clay_pct": 20}, {"clay_pct": 100}, {"sand_pct": 100}, {"silt_pct": 99.5}]


@pytest.mark.parametrize("alone", _ALONE)
def test_clay_fit_refuses_a_sample_without_a_usable_estimate(alone):
    # Hospital verdict on PR 1976: one SoilGrids fraction alone gives no clay estimate.
    request = _clay_request(_apart([3, 3, 3]), folds=3)
    request.calibration_samples[4].feature = TextureFeatureVector(
        zone_id="no-estimate", bare_bands={}, soilgrids=alone
    )
    cv = build_texture_probability(request).spatial_cv
    assert cv["reason"] == "distinct_located_samples_with_estimates_required"
    assert cv["metrics"] == {}


@pytest.mark.parametrize("alone", _ALONE)
def test_texture_map_leaves_out_a_zone_with_one_fraction_alone(alone):
    request = TextureProbabilityRequest(
        tenant_id="test",
        field_id="field",
        geometry_hash="hash",
        features=[TextureFeatureVector(zone_id="alone", bare_bands={}, soilgrids=alone)],
    )
    product = build_texture_probability(request)
    assert product.zones == []
    assert product.provenance["zones_without_usable_inputs"] == ["alone"]


def _three_fractions(silt):
    request = TextureProbabilityRequest(
        tenant_id="test",
        field_id="field",
        geometry_hash="hash",
        features=[
            TextureFeatureVector(
                zone_id="three",
                bare_bands={},
                soilgrids={"clay_pct": 30, "sand_pct": 40, "silt_pct": silt},
            )
        ],
    )
    return build_texture_probability(request)


@pytest.mark.parametrize("silt", [32, 28, 31.5, 28.5, 31.0625, 28.9375])
def test_texture_map_leaves_out_three_fractions_that_do_not_close(silt):
    # Hospital verdict on PR 1976 at ba8bd27f: three fractions summing to 102 or 98 are
    # not one soil. Without the closure check they were rescaled and mapped. The totals a
    # half and a sixteenth of a point past the bound keep the bound itself at one point
    # (verdict at eaa6d5b4: with whole totals only, a bound of 1.5 passed).
    product = _three_fractions(silt)
    assert product.zones == []
    assert product.provenance["zones_without_usable_inputs"] == ["three"]


@pytest.mark.parametrize("silt", [31, 29])
def test_texture_map_rescales_three_fractions_within_one_point_of_closing(silt):
    # The check allows a total within one point of 100 and rescales it to 100.
    product = _three_fractions(silt)
    (zone,) = product.zones
    total = 70 + silt
    assert zone.estimated_clay_pct == pytest.approx(3000 / total, abs=1e-3)
    assert zone.estimated_silt_pct == pytest.approx(silt * 100 / total, abs=1e-3)
    assert product.provenance["zones_without_usable_inputs"] == []


def test_clay_fit_reports_root_mean_square_error_apart_from_the_mean_error():
    # Hospital verdict on PR 1976. Estimate 20 everywhere; observed 20, 20 and 26. Holding
    # out either of the first two blocks trains a correction of +3 and misses by 3; holding
    # out the last trains none and misses by 6. Unequal errors keep the two measures apart.
    blocks = [
        (x, y, 3, 20, observed) for (x, y), observed in zip(_APART, (20, 20, 26), strict=True)
    ]
    cv = _clay_cv(blocks, folds=3)
    assert [f["clay_bias_correction"] for f in cv["fold_metrics"]] == [3, 3, 0]
    assert [f["mae"] for f in cv["fold_metrics"]] == [3, 3, 6]
    assert cv["metrics"]["mae"] == 4
    assert cv["metrics"]["rmse"] == pytest.approx(18**0.5, abs=1e-12)
    assert cv["metrics"]["baseline_mae"] == 2


def test_clay_fit_measures_error_over_the_samples_and_not_over_the_folds():
    # Lab receipt 1976-v2, C07. Two folds over four blocks: the first holds out blocks one
    # and three, the second blocks two and four. Estimate 20 everywhere; observed 20, 23, 26
    # and 20, with six samples in the last block. The first fold trains +1 and misses by 1
    # and 5; the second trains +3 and misses by 0 and 3. Errors differ inside a fold and the
    # folds differ in size, so a measure taken from the folds' own figures is another number.
    blocks = [
        (500, 1500, 3, 20, 20),
        (510, 1500, 3, 20, 23),
        (520, 1500, 3, 20, 26),
        (530, 1500, 6, 20, 20),
    ]
    cv = _clay_cv(blocks, folds=2)
    assert [f["clay_bias_correction"] for f in cv["fold_metrics"]] == [1, 3]
    assert [f["test_n"] for f in cv["fold_metrics"]] == [6, 9]
    assert [f["mae"] for f in cv["fold_metrics"]] == [3, 2]
    assert cv["metrics"]["mae"] == pytest.approx(36 / 15, abs=1e-12)
    assert cv["metrics"]["rmse"] == pytest.approx((132 / 15) ** 0.5, abs=1e-12)
    assert cv["metrics"]["baseline_mae"] == pytest.approx(27 / 15, abs=1e-12)


def test_clay_fit_refuses_fewer_occupied_blocks_than_folds():
    # S12: nine samples are enough for three folds, but they sit in two blocks.
    two_blocks = [(500, 1500, 5, 20, 22), (510, 1500, 4, 20, 22)]
    cv = _clay_cv(two_blocks, folds=3)
    assert cv["reason"] == "insufficient_spatial_blocks"
    assert cv["metrics"] == {}


def test_clay_fit_spreads_every_block_over_the_folds_in_turn():
    # S6: five blocks over two folds. Blocks are taken in order, alternating between the
    # folds, so the first fold holds blocks one, three and five and no block is left out.
    blocks = [(500 + 10 * i, 1500, 3 + i, 20, 22) for i in range(5)]
    cv = _clay_cv(blocks, folds=2)
    assert cv["status"] == "evaluated"
    assert [f["held_blocks"] for f in cv["fold_metrics"]] == [3, 2]
    assert [f["test_n"] for f in cv["fold_metrics"]] == [3 + 5 + 7, 4 + 6]
    assert [f["train_n"] for f in cv["fold_metrics"]] == [4 + 6, 3 + 5 + 7]


@pytest.mark.parametrize(
    ("train_estimate", "train_observed", "test_estimate", "test_observed"),
    [
        # Correction +40 would put the held-out estimate at 120: it is held at 100.
        (20, 60, 80, 95),
        # Correction -40 would put the held-out estimate at -30: it is held at 0.
        (60, 20, 10, 5),
    ],
)
def test_corrected_clay_stays_inside_zero_to_one_hundred(
    train_estimate, train_observed, test_estimate, test_observed
):
    # S7: without the clamp the first fold's error would be 25 or 35, not 5.
    blocks = [
        (500, 1500, 3, test_estimate, test_observed),
        (510, 1500, 3, train_estimate, train_observed),
        (520, 1500, 3, train_estimate, train_observed),
    ]
    first = _clay_cv(blocks, folds=3)["fold_metrics"][0]
    assert abs(first["clay_bias_correction"]) == 40
    assert first["mae"] == 5


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [
        ("easting_m", 99999.9, False),
        ("easting_m", 100000, True),
        ("easting_m", 900000, True),
        ("easting_m", 900000.1, False),
        ("northing_m", -0.1, False),
        ("northing_m", 0, True),
        ("northing_m", 10000000, True),
        ("northing_m", 10000000.1, False),
    ],
)
def test_calibration_sample_coordinates_stay_inside_a_utm_zone(field, value, accepted):
    # S10: the contract's bounds are the only check on these coordinates.
    from pydantic import ValidationError

    from shared.contracts.soil.p2 import TextureCalibrationSample

    feature = TextureFeatureVector(zone_id="z", bare_bands={}, soilgrids={})
    values = {"feature": feature, "clay_pct": 20, "sand_pct": 40, "silt_pct": 40, field: value}
    if accepted:
        assert getattr(TextureCalibrationSample(**values), field) == value
    else:
        with pytest.raises(ValidationError):
            TextureCalibrationSample(**values)


def _clay_validation_request(epsg=32738, lower=False):
    from shared.contracts.soil.p2 import TextureCalibrationSample

    samples = []
    for block in range(5):
        predicted, measured = (90, 90) if block == 0 else (0, 100)
        if lower:
            predicted, measured = 100 - predicted, 100 - measured
        for index in range(3):
            feature = TextureFeatureVector(
                zone_id=f"{block}-{index}",
                bare_bands={},
                soilgrids={"clay_pct": predicted, "sand_pct": 100 - predicted},
            )
            samples.append(
                TextureCalibrationSample(
                    feature=feature,
                    clay_pct=measured,
                    sand_pct=100 - measured,
                    silt_pct=0,
                    easting_m=500000 + block * 3000 + index,
                    northing_m=8500000,
                )
            )
    return TextureProbabilityRequest(
        tenant_id="t",
        field_id="f",
        geometry_hash="g",
        features=[samples[0].feature],
        calibration_samples=samples,
        validation_utm_epsg=epsg,
        validation_block_m=1000,
    )


@pytest.mark.parametrize("epsg", [32601, 32660, 32701, 32760])
def test_spatial_cv_accepts_utm_zone_boundaries(epsg):
    cv = build_texture_probability(_clay_validation_request(epsg)).spatial_cv
    assert cv["status"] == "evaluated"
    assert cv["utm_epsg"] == epsg
    assert cv["buffer_blocks"] == 1
    assert cv["scope"] == "diagnostic_clay_bias_only"


@pytest.mark.parametrize("epsg", [None, 32600, 32661, 32700, 32761])
def test_spatial_cv_rejects_non_utm_zone_boundaries(epsg):
    cv = build_texture_probability(_clay_validation_request(epsg)).spatial_cv
    assert cv["status"] == "not_evaluated"
    assert cv["reason"] == "utm_grid_required"
    assert cv["metrics"] == {}


def test_spatial_cv_rejects_duplicate_coordinates_even_with_distinct_zone_ids():
    req = _clay_validation_request()
    first, second = req.calibration_samples[:2]
    assert first.feature.zone_id != second.feature.zone_id
    second.easting_m = first.easting_m
    second.northing_m = first.northing_m
    cv = build_texture_probability(req).spatial_cv
    assert cv["status"] == "not_evaluated"
    assert cv["reason"] == "distinct_located_samples_with_estimates_required"
    assert cv["metrics"] == {}


@pytest.mark.parametrize("lower", [False, True])
def test_spatial_cv_clamps_both_extremes_without_changing_map(lower):
    req = _clay_validation_request(lower=lower)
    product = build_texture_probability(req)
    cv = product.spatial_cv
    assert cv["status"] == "evaluated"
    assert product.zones[0].estimated_clay_pct == (10 if lower else 90)
    assert [f["mae"] for f in cv["fold_metrics"]] == [10, 25, 25, 25, 25]
    assert cv["metrics"] == pytest.approx({"mae": 22, "rmse": 520**0.5, "baseline_mae": 80})
