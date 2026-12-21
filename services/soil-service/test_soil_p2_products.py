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
