"""Last-recorded reads for the field screen; the normal 45-day API remains unchanged."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import main
import pytest
import vegetation_runtime as runtime
from fastapi import FastAPI
from routers import analysis

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("capture", ["2004-01-03", "2004-01-04T02:15:00+03:00"])
def test_field_screen_reads_old_observation_by_acquisition_not_generation(monkeypatch, capture):
    real_client = httpx.AsyncClient
    calls = []

    async def raster(req):
        calls.append((dict(req.url.params), req.headers["x-tenant-id"]))
        point = {
            "datetime": capture,
            "mean": 0.0,
            "scene_id": "S2_L2A_scene",
            "quality_gate_passed": True,
            "valid_pixel_ratio": 1.0,
        }
        return httpx.Response(
            200,
            json={
                "field_id": "f1",
                "index": "ndvi",
                "real_data": True,
                "available": True,
                "generated_at": "2099-12-01",
                "points": [point],
            },
        )

    monkeypatch.setattr(
        runtime.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(raster), **kw),
    )
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": "t1"})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: "t1")

    async def field(*args, **kw):
        return {"name": "Field"}

    monkeypatch.setattr(main, "load_field", field)
    app = FastAPI()
    app.include_router(analysis.router)

    async def verify():
        async with real_client(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            response = await api.get(
                "/v1/ndvi/current/f1?last_known=true", headers={"Authorization": "Bearer fixture"}
            )
            assert response.status_code == 200
            data = response.json()
            assert data["ndvi"]["current"] == 0.0
            assert data["acquisition_date"] == capture
            assert data["data_available_at"] == "2099-12-01"
            assert data["field_id"] == "f1" and data["real_data"]

    asyncio.run(verify())
    assert len(calls) == 1
    assert calls[0][1] == "t1"
    assert calls[0][0]["latest"] == "1"
    assert "since" not in calls[0][0]
    assert calls[0][0]["before"] == (datetime.now(UTC).date() + timedelta(days=1)).isoformat()


@pytest.mark.parametrize("capture", [None, "bad", "2024-02-31", "2099-12-04T00:00:00Z"])
def test_no_observation_time_from_retrieval_or_future(monkeypatch, capture):
    async def response(*args, **kw):
        return {
            "generated_at": "2025-01-01",
            "points": [
                {
                    "datetime": capture,
                    "mean": 0.5,
                    "scene_id": "s",
                    "quality_gate_passed": True,
                    "valid_pixel_ratio": 1.0,
                }
            ],
        }, "OK"

    monkeypatch.setattr(runtime, "_real_timeseries_from_raster", response)
    observed, code = asyncio.run(runtime._current_ndvi_from_raster("f1", tenant_id="t1", days=None))
    assert observed is None and code == "RASTER_RESPONSE_INVALID"
