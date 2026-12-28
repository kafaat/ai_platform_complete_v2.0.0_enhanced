from __future__ import annotations

import sys
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from raster_indicator_product import from_grid_response  # noqa: E402
from routers import fields  # noqa: E402


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_ratio", [1.0, 0.0, None])
async def test_bundle_reports_consistent_single_scene(monkeypatch, valid_ratio):
    monkeypatch.setattr(fields, "_require_service_token", lambda token: None)

    async def allow_field(field_id: str, **kwargs):
        return None

    async def resolve(field_id: str, index: str, date: str, *, confirmed: bool):
        return {"field_id": field_id, "scene_id": "scene-1", "acquisition_date": "2026-07-10"}

    def grid(layer, index, date, size):
        payload = {
            "field_id": layer["field_id"],
            "index": index,
            "real_data": True,
            "date": "2026-07-10",
            "stats": {"mean": 0.0},
            "valid_pixel_ratio": valid_ratio,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "cloud_pct": 0.0,
        }
        payload["indicator_product"] = from_grid_response(payload)
        return payload

    monkeypatch.setattr(fields, "_require_field_tenant", allow_field)
    monkeypatch.setattr(fields, "_resolve_field_layer", resolve)
    monkeypatch.setattr(fields, "_grid_from_cog", grid)

    result = await fields.field_indicator_observation_bundle(
        "field-1", indices="ndvi,ndmi,ndvi", date="latest", grid=16, x_agent_token="token"
    )

    assert result["requested"] == ["ndvi", "ndmi"]
    assert result["bundle_consistency"] is True
    assert result["mixed_scene"] is False
    if valid_ratio == 1.0:
        assert result["scene_ids"] == ["scene-1"]
        assert set(result["observations"]) == {"ndvi", "ndmi"}
        assert result["complete"] is True  # measured zero is still an observation
    else:
        assert result["scene_ids"] == []
        assert result["observations"] == {}
        assert set(result["unavailable"]) == {"ndvi", "ndmi"}
        assert result["complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("mask", "given"), [(None, False), ("sentinel2_scl/1", True)])
async def test_bundle_leaves_out_an_image_whose_cloud_no_mask_took_out(monkeypatch, mask, given):
    async def allow_field(field_id: str, **kwargs):
        return None

    async def resolve(field_id: str, index: str, date: str, *, confirmed: bool):
        return {"field_id": field_id, "scene_id": "scene-1", "acquisition_date": "2026-07-10"}

    def grid(layer, index, date, size):
        payload = {
            "field_id": layer["field_id"],
            "index": index,
            "real_data": True,
            "date": "2026-07-10",
            "stats": {"mean": 0.7},
            "valid_pixel_ratio": 1.0,
            "cloud_pct": 60.0,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "provenance": {"scene_id": "scene-1", "qa_mask_version": mask},
        }
        payload["indicator_product"] = from_grid_response(payload)
        return payload

    monkeypatch.setattr(fields, "_require_service_token", lambda token: None)
    monkeypatch.setattr(fields, "_require_field_tenant", allow_field)
    monkeypatch.setattr(fields, "_resolve_field_layer", resolve)
    monkeypatch.setattr(fields, "_grid_from_cog", grid)

    result = await fields.field_indicator_observation_bundle(
        "field-1", indices="ndvi", date="latest", grid=16, x_agent_token="token"
    )

    assert set(result["observations"]) == ({"ndvi"} if given else set())
    assert result["unavailable"] == ({} if given else {"ndvi": "product_quality_unavailable"})


@pytest.mark.asyncio
async def test_bundle_marks_mixed_scenes(monkeypatch):
    monkeypatch.setattr(fields, "_require_service_token", lambda token: None)

    async def allow_field(field_id: str, **kwargs):
        return None

    async def resolve(field_id: str, index: str, date: str, *, confirmed: bool):
        scene = "scene-a" if index == "ndvi" else "scene-b"
        return {"field_id": field_id, "scene_id": scene, "acquisition_date": "2026-07-10"}

    def grid(layer, index, date, size):
        return {
            "real_data": True,
            "date": layer["acquisition_date"],
            "stats": {"mean": 0.5},
            "cloud_pct": 0.0,
            "valid_pixel_ratio": 1.0,
            "field_coverage": {"valid_pixel_ratio": 1.0},
            "indicator_product": {
                "quality_gate_passed": True,
                "valid_pixel_ratio": 1.0,
                "provenance": {"scene_id": layer["scene_id"]},
            },
        }

    monkeypatch.setattr(fields, "_require_field_tenant", allow_field)
    monkeypatch.setattr(fields, "_resolve_field_layer", resolve)
    monkeypatch.setattr(fields, "_grid_from_cog", grid)

    result = await fields.field_indicator_observation_bundle(
        "field-1", indices="ndvi,ndmi", date="latest", grid=16, x_agent_token="token"
    )

    assert result["bundle_consistency"] is False
    assert result["mixed_scene"] is True
    assert result["scene_ids"] == ["scene-a", "scene-b"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spacings", "expected"),
    [([7.5, 7.5], 7.5), ([7.5, 20.0], None), ([7.5, None], None), ([None, None], None)],
)
async def test_field_indices_reports_spacing_only_when_observed_products_agree(
    monkeypatch, spacings, expected
):
    from routers import observability

    async def resolve(field_id, index, date, **kwargs):
        return {
            "index": index,
            "cloud_pct": 0.0,
            "valid_pixel_ratio": 1.0,
            "field_coverage": {"valid_pixel_ratio": 1.0},
        }

    def grid(layer, index, date, size, object_store):
        spacing = dict(zip(["ndvi", "ndmi"], spacings, strict=True))[index]
        return {
            "stats": {"mean": 0.25},
            "grid": [[0.25]],
            "spatial_sampling": {"output_pixel_size_m": [spacing, spacing]} if spacing else None,
        }

    monkeypatch.setattr(observability, "AGENT_TOKEN", "test-token")
    monkeypatch.setattr(observability, "resolve_field_layer", resolve)
    monkeypatch.setattr(observability, "grid_from_cog", grid)
    result = await observability.field_indices(
        "field-1", date="latest", indices="ndvi,ndmi", x_agent_token="test-token"
    )
    assert result["real_data"] is True
    assert result["resolution_m"] == expected


# --- /v1/indices evidence gate (register case 1) ---------------------------------------------
# A mean computed from 5% clear pixels (quality_score 0.0-0.05) was served to field-intelligence
# exactly like a clear-sky mean. It is now withheld with its reasons; clear values are unchanged.


async def _indices_with_layers(monkeypatch, layers: dict):
    from routers import observability

    async def resolve(field_id, index, date, **kwargs):
        return layers.get(index)

    def grid(layer, index, date, size, object_store):
        return {"stats": {"mean": layer["mean"]}, "grid": [[layer["mean"]]], "date": "2026-07-10"}

    monkeypatch.setattr(observability, "AGENT_TOKEN", "test-token")
    monkeypatch.setattr(observability, "resolve_field_layer", resolve)
    monkeypatch.setattr(observability, "grid_from_cog", grid)
    return await observability.field_indices(
        "field-1", date="latest", indices="ndvi,ndmi", x_agent_token="test-token"
    )


CLEAR = {
    "mean": 0.62,
    "quality_score": 0.95,
    "cloud_pct": 5.0,
    "qa_mask_version": "sentinel2_scl/1",
    "cloud_mask_applied": True,
    "valid_pixel_ratio": 0.7,
    "field_coverage": {"valid_pixel_ratio": 0.97},
}


@pytest.mark.asyncio
async def test_cloudy_low_quality_mean_is_withheld_not_served(monkeypatch):
    cloudy = {"mean": 0.78, "quality_score": 0.05, "cloud_pct": 95.0}
    result = await _indices_with_layers(monkeypatch, {"ndvi": cloudy})
    assert result["ndvi"] is None
    assert result["withheld_values"] == {"ndvi": 0.78}
    assert result["evidence_sufficient"] is False
    assert "quality_score_below_minimum" in result["evidence_insufficient_reasons"]
    assert result["cloud_pct"] == 95.0
    assert result["real_data"] is False and result["note"].startswith("evidence_insufficient")


@pytest.mark.asyncio
async def test_low_field_coverage_mean_is_withheld(monkeypatch):
    sparse = {**CLEAR, "field_coverage": {"valid_pixel_ratio": 0.05}}
    result = await _indices_with_layers(monkeypatch, {"ndvi": CLEAR, "ndmi": sparse})
    assert result["ndvi"] == 0.62 and result["ndmi"] is None
    assert result["evidence"]["ndmi"]["reasons"] == ["valid_pixel_share_below_minimum"]
    assert result["evidence_sufficient"] is False
    assert result["field_valid_pixel_ratio"] == 0.97


@pytest.mark.asyncio
async def test_clear_values_are_served_with_sufficient_evidence(monkeypatch):
    result = await _indices_with_layers(
        monkeypatch, {"ndvi": CLEAR, "ndmi": {**CLEAR, "mean": 0.2}}
    )
    assert (result["ndvi"], result["ndmi"]) == (0.62, 0.2)
    assert result["evidence_sufficient"] is True
    assert result["evidence_insufficient_reasons"] == []
    assert "withheld_values" not in result
    assert result["real_data"] is True and result["note"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, None),
        ({"cloud_pct": 0.0, "qa_mask_version": None}, None),
        ({"qa_mask_version": None}, "cloud_not_accounted_for"),
        ({"cloud_pct": None, "qa_mask_version": None}, "cloud_not_accounted_for"),
        ({"cloud_mask_applied": False}, "cloud_not_accounted_for"),
        ({"cloud_mask_applied": "true"}, "cloud_not_accounted_for"),
        ({"field_coverage": None}, "valid_pixel_share_not_measured"),
        ({"field_coverage": None, "valid_pixel_ratio": 1.0}, "valid_pixel_share_not_measured"),
        ({"field_coverage": {"valid_pixel_ratio": 0.6}}, None),
        ({"field_coverage": {"valid_pixel_ratio": "x"}}, "valid_pixel_share_not_measured"),
        ({"field_coverage": "x"}, "valid_pixel_share_not_measured"),
        ({"valid_pixel_ratio": None}, "valid_pixel_share_not_measured"),
        ({"valid_pixel_ratio": 0.0}, "valid_pixel_share_below_minimum"),
    ],
)
async def test_field_means_follow_the_rule_of_every_other_reader(monkeypatch, change, reason):
    result = await _indices_with_layers(monkeypatch, {"ndvi": CLEAR | change, "ndmi": CLEAR})
    assert result["ndmi"] == 0.62
    assert result["ndvi"] == (None if reason else 0.62)
    assert result["evidence"]["ndvi"]["reasons"] == ([reason] if reason else [])


@pytest.mark.parametrize("applied", [False, None, "true", 1])
def test_a_mask_that_was_not_applied_accounts_for_no_cloud(applied):
    from raster_indices_evidence import assess_layer

    for mask in ("sentinel2_scl/1", "cdse-native-scl-datamask/3"):
        named = CLEAR | {"index": "ndvi", "cloud_pct": 30.0, "qa_mask_version": mask}
        assert assess_layer(named)["reasons"] == []
        refused = assess_layer(named | {"cloud_mask_applied": applied})
        assert (refused["sufficient"], refused["reasons"]) == (False, ["cloud_not_accounted_for"])
        # A sky reported clear needs no mask, and radar none at all.
        assert assess_layer(named | {"cloud_mask_applied": applied, "cloud_pct": 0})["sufficient"]
        assert assess_layer(named | {"cloud_mask_applied": applied, "index": "rvi"})["sufficient"]


def test_radar_needs_no_cloud_mask():
    from raster_indices_evidence import assess_layer

    seen = CLEAR | {"cloud_pct": None, "qa_mask_version": None}
    assert assess_layer(seen | {"index": "rvi"})["sufficient"] is True
    assert assess_layer(seen | {"index": "ndvi"})["sufficient"] is False


@pytest.mark.parametrize(
    ("taken", "day", "instant"),
    [
        ("2026-12-26T00:15:00+03:00", "2026-12-25", "2026-12-25T21:15:00+00:00"),
        ("2026-12-26", "2026-12-26", None),
        ("not-a-date", None, None),
        (None, None, None),
    ],
)
def test_the_evidence_of_an_index_names_its_own_day(taken, day, instant):
    from raster_indices_evidence import assess_layer

    evidence = assess_layer(CLEAR | {"index": "ndvi", "acquisition_date": taken})
    assert (evidence["observed_at"], evidence["acquisition_datetime"]) == (day, instant)
