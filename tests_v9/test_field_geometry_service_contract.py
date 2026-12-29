"""Field request to terrain extent across the platform and raster dependency boundary."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_field_api_to_raster_grid(monkeypatch):
    import numpy as np
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from shapely.geometry import shape

    features = pytest.importorskip("rasterio.features")
    services = Path(__file__).resolve().parents[1] / "services"
    monkeypatch.syspath_prepend(str(services / "sahool-platform"))
    monkeypatch.syspath_prepend(str(services / "raster-service"))
    from api.field_models import FieldCreateRequest
    from api.gis_geometry_guard import guard_field_geometry
    from terrain_analysis import field_terrain_extent

    app = FastAPI()

    @app.post("/contract")
    def validate(req: FieldCreateRequest):
        guarded = guard_field_geometry(req.geometry)
        return {
            "geometry": guarded.geometry,
            "crop": req.crop,
            "area_ha": guarded.area_ha,
            "bbox": guarded.bbox,
        }

    payload = {
        "name": "قطعة",
        "crop": None,
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [[44, 15], [44.001, 15], [44.001, 15.001], [44, 15.001], [44, 15]],
            ],
        },
    }
    with TestClient(app) as client:
        assert client.post("/contract", json={**payload, "geometry": None}).status_code == 422
        response = client.post("/contract", json=payload)
        assert response.status_code == 200, response.text
    data = response.json()
    bbox, ring = field_terrain_extent(data["geometry"])
    assert bbox == [data["bbox"][k] for k in ("min_lng", "min_lat", "max_lng", "max_lat")]
    assert tuple(bbox) == shape(data["geometry"]).bounds
    assert data["crop"] is None and 1.1 < data["area_ha"] < 1.3
    assert features.bounds(data["geometry"]) == tuple(bbox)
    assert np.isfinite(np.asarray(ring)).all()
    assert field_terrain_extent(None) == (None, None)
