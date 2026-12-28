"""EO-03/04 exercise both authenticated routes and real monthly reducers."""

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVICE = str(Path(__file__).resolve().parent)
if SERVICE not in sys.path:
    sys.path.insert(0, SERVICE)

import raster_settings  # noqa: E402
from routers import timeseries_routes  # noqa: E402

pytestmark = pytest.mark.unit
SCOPE = {"tenant_id": "t", "field_id": "f", "season_id": "s", "indicator": "ndvi"}
SEASON = dict(
    SCOPE,
    start="2026-03-01",
    end="2026-05-01",
    as_of="2026-03-05T00:00:00Z",
    min_valid_fraction=0.7,
)


def scene(day=1, **changes):
    bands = [
        {
            "band_id": name,
            "native_gsd_m": 10,
            "central_wavelength_nm": wave,
            "bandwidth_nm": width,
            "radiometric_unit": "surface_reflectance",
        }
        for name, wave, width in [("B04", 665, 30), ("B08", 842, 115)]
    ]
    return {
        **SCOPE,
        "provider": "cdse",
        "sensor_id": "MSI",
        "platform": "sentinel-2a",
        "processing_level": "L2A",
        "bands": bands,
        "scene_id": str(day),
        "provenance": "DERIVED",
        "datetime": f"2026-03-0{day}T08:00:00Z",
        "available_at": f"2026-03-0{day}T09:00:00Z",
        "resampling_method": "native",
        "valid_pixel_fraction": 0.8,
        "mean": 0.0,
        **changes,
    }


@pytest.fixture(params=["analyze", "parallel"])
def post(monkeypatch, request):
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "test-eo")
    app = FastAPI()
    app.include_router(timeseries_routes.router)
    with TestClient(app) as client:

        def send(rows, season=SEASON, token="test-eo", **extra):
            body = {"scene_values": rows, **extra}
            if season is not None:
                body["season"] = season
            return client.post(
                "/v1/imagery/timeseries/" + request.param,
                headers={"X-Agent-Token": token},
                json=body,
            )

        yield send


def test_the_season_says_what_the_trend_is_of(post):
    rows = [
        scene(datetime="2026-03-05T08:00:00Z", available_at="2026-03-05T09:00:00Z", mean=0.3),
        scene(
            datetime="2026-04-05T08:00:00Z",
            available_at="2026-04-05T09:00:00Z",
            mean=0.6,
            scene_id="april",
        ),
    ]
    season = {**SEASON, "as_of": "2026-05-01T00:00:00Z"}
    for extra in ({}, {"index": "ndvi"}, {"index": " NDVI "}, {"index": ""}):
        trend = post(rows, season, **extra).json()["trend"]
        assert (trend["index"], trend["direction"]) == ("ndvi", "improving")
    assert post(rows, season, index="ndsi").status_code == 422  # another index than the season's


def test_generic_rows_can_omit_opt_in_season_metadata(post):
    rows = [{"date": "2026-03-01", "mean": 0.0}, {"date": "2026-03-02", "mean": None}]
    result = post(rows, season=None)
    assert result.status_code == 200
    report = result.json()
    assert report["scenes_used"] == 1
    assert report["monthly_composite"][0]["median"] == 0.0
    assert "field_season" not in report
    assert post(rows).status_code == 422


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"end": "2026-02-28"}, "invalid season extent"),
        ({"end": "2036-03-10"}, "invalid season extent"),
        ({"as_of": "2026-03-01T00:30:00+02:00"}, "cutoff precedes season"),
        ({"as_of": "2026-03-05"}, "expected ISO timestamp"),
    ],
)
def test_rejects_invalid_season_period_even_without_observations(post, changes, message):
    result = post([], season={**SEASON, **changes})
    assert result.status_code == 422
    assert message in result.json()["detail"][0]["msg"]


def test_capture_must_fall_on_an_inclusive_utc_season_day(post):
    season = dict(SEASON, end="2026-03-01")
    inside = scene(datetime="2026-03-02T00:15:00+02:00", available_at="2026-03-01T23:00:00Z")
    result = post([inside], season)
    assert result.status_code == 200
    (day,) = result.json()["field_season"]["daily_mask"]
    assert day == {"day": "2026-03-01", "valid": True, "source": inside}
    outside = scene(datetime="2026-03-01T23:30:00-02:00", available_at="2026-03-02T02:00:00Z")
    result = post([outside], season)
    assert result.status_code == 422
    assert result.json()["detail"] == "Invalid field season observations"


def test_temporal_masks_as_of_and_zero(post):
    rows = [
        scene(),
        scene(mean=0.9, scene_id="alternate", valid_pixel_fraction=0.7),
        scene(2, mean=None),
        scene(3, valid_pixel_fraction=None),
        scene(4, available_at="2026-03-06T09:00:00Z"),
        scene(5),
    ]
    result = post(rows).json()
    assert result == post(rows[::-1]).json()
    assert result["scenes_used"] == 1
    mask = result["field_season"]["daily_mask"]
    assert [day["valid"] for day in mask] == [True, False, False, False, False]
    assert mask[0]["source"] == scene()
    assert [m["reasons"][0] for m in mask[1:]] == [
        "missing_value",
        "insufficient_coverage",
        "no_observation",
        "no_observation",
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"field_id": "f2"},
        {"season_id": "other"},
        {"tenant_id": "t2"},
        {"indicator": "ndmi"},
        {"provenance": "SYNTHETIC"},
        {"valid_pixel_fraction": True},
        {"valid_pixel_fraction": 1.1},
        {"mean": -1.1},
        {"datetime": "2026-03-01T10:00:00Z"},
        {"available_at": "2026-03-01T10:00:00"},
        {"bands": [scene()["bands"][0]] * 2},
        {"bands": [dict(scene()["bands"][0], native_gsd_m=0), scene()["bands"][1]]},
    ],
)
def test_invalid_observation(post, changes):
    assert post([scene(**changes)]).status_code == 422


def test_auth_duplicates_and_units(post):
    assert post([scene()], token="wrong").status_code == 401
    assert post([scene(), scene()]).status_code == 422
    toa = [dict(b, radiometric_unit="toa_reflectance") for b in scene()["bands"]]
    assert post([scene(), scene(2, bands=toa)]).status_code == 422
    assert post([scene()], season=dict(SEASON, min_valid_fraction=0)).status_code == 422


def test_radar(post):
    bands = [
        {
            "band_id": p,
            "polarization": p,
            "native_gsd_m": 10,
            "incidence_angle_deg": 36,
            "radiometric_unit": "sigma0_db",
        }
        for p in ("VV", "VH")
    ]
    row = scene(
        indicator="rvi",
        bands=bands,
        platform="sentinel-1",
        sensor_id="SAR",
        processing_level="GRD",
    )
    season = dict(SEASON, indicator="rvi")
    result = post([row], season)
    assert result.status_code == 200
    assert result.json()["scenes_used"] == 1
    assert post([dict(row, mean=-0.1)], season).status_code == 422
    bands[0]["polarization"] = "HH"
    assert post([row], season).status_code == 422
    bands[0]["polarization"] = "VV"
    bands[0]["radiometric_unit"] = "sigma0_linear"
    assert post([row], season).status_code == 422


@pytest.mark.parametrize(
    ("index", "band_id", "wavelength"),
    [("ndvi", "B04", 665), ("ndre", "B05", 705), ("ndmi", "B11", 1610)],
)
def test_spectral_roles(post, index, band_id, wavelength):
    season = dict(SEASON, indicator=index)
    row = scene(indicator=index)
    partner, nir = row["bands"]
    partner.update(band_id=band_id, central_wavelength_nm=wavelength)
    assert post([row], season).status_code == 200
    nir["central_wavelength_nm"] = wavelength
    assert post([row], season).status_code == 422
    nir["central_wavelength_nm"] = 842
    partner["central_wavelength_nm"] = 705 if index == "ndvi" else 665
    assert post([row], season).status_code == 422
