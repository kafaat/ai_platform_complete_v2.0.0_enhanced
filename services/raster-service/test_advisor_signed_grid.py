"""Provider verification follows a validated layer through a real grid read."""

from types import SimpleNamespace

import layer_lookup
import ndvi_revision
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "verified,revision,ratio,expected",
    [
        (True, ndvi_revision.SIGNED_NATIVE, 0.9, True),
        (False, ndvi_revision.SIGNED_NATIVE, 0.9, False),
        (True, ndvi_revision.LEGACY_NATIVE, 0.9, False),
        (True, ndvi_revision.SIGNED_NATIVE, 0, False),
    ],
)
def test_grid_exposes_only_the_verified_native_revision(
    tmp_path, verified, revision, ratio, expected
):
    path = tmp_path / "ndvi.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=2,
        width=2,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(44, 15, 0.01, 0.01),
    ) as dst:
        dst.write(np.full((2, 2), 0.45, dtype="float32"), 1)
    layer = {
        "cog_url": str(path),
        "field_id": "fld_1",
        "acquisition_date": "2026-12-16",
        "scene_id": "cdse:sh:123",
        "valid_pixel_ratio": ratio,
        "field_coverage": {"valid_pixel_ratio": 1.0},
        "cloud_mask_applied": True,
        "algorithm_version": revision,
        "qa_mask_version": "cdse-native-scl-datamask/3",
        "signed_ndvi_verified": verified,
    }
    grid = layer_lookup.grid_from_cog(
        layer, "ndvi", "latest", 2, SimpleNamespace(to_gdal_path=lambda p: p)
    )
    assert grid.get("signed_ndvi_verified", False) is expected


def test_available_dates_excludes_foreign_and_stale_cached_assets(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    import db_persist
    from routers import fields

    base = {
        "field_id": "f",
        "tenant_id": "t",
        "index": "ndvi",
        "cog_url": "asset.tif",
        "acquisition_date": "2026-12-16",
    }
    layers = {
        "current": {**base, "scene_id": "current"},
        "stale": {**base, "asset_status": "stale", "acquisition_date": "2026-12-15"},
        "other": {**base, "tenant_id": "other", "acquisition_date": "2026-12-14"},
        "wrong": {**base, "field_id": "wrong", "acquisition_date": "2026-12-13"},
    }
    monkeypatch.setattr(fields, "_require_field_tenant", AsyncMock())
    monkeypatch.setattr(fields, "_REQ_TENANT", SimpleNamespace(get=lambda: "t"))
    monkeypatch.setattr(fields, "_field_layers", {"f": list(layers)})
    monkeypatch.setattr(fields, "_layers", layers)
    monkeypatch.setattr(db_persist, "list_available_asset_dates", AsyncMock(return_value=[]))
    result = asyncio.run(
        fields.field_available_dates("f", index="ndvi", limit=100, include_provider=False, months=1)
    )
    assert [row["scene_id"] for row in result["dates"]] == ["current"]
