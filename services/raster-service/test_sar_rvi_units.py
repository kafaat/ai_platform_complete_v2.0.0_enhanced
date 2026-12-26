"""SAR RVI: no valid pixel is no mean, and the backscatter unit must be declared.

Measured defects at 435be0f6: ``sar_rvi.compute_rvi`` returned ``rvi_mean=0.0`` when no
pixel was valid (all missing, or dB values read as linear power), and
``layer_lookup.rvi_from_sar_cog`` read every SAR COG as linear power with no unit check.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import layer_lookup
import numpy as np
import pytest
import rasterio
import sar_rvi
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit

VV, VH = 0.1, 0.02  # linear power
EXPECTED = round(4 * VH / (VV + VH), 4)


def test_no_valid_pixel_has_no_mean():
    assert sar_rvi.compute_rvi([[None, None]], [[None, None]])["rvi_mean"] is None
    db_as_linear = sar_rvi.compute_rvi([[-12.0, -11.0]], [[-18.0, -17.5]])
    assert db_as_linear["valid_pixels"] == 0 and db_as_linear["rvi_mean"] is None


def test_valid_pixels_keep_their_mean():
    assert sar_rvi.compute_rvi([[VV]], [[VH]])["rvi_mean"] == EXPECTED


@pytest.mark.parametrize(
    ("units", "expected"),
    [
        (("linear", "linear"), False),
        (("dB", "dB"), True),
        (("", ""), None),
        (("linear", "dB"), None),
        (("m", "m"), None),
    ],
)
def test_declared_unit(units, expected):
    assert sar_rvi.declared_in_db(units) is expected


def _sar_cog(path, vv, vh, units=None):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        count=2,
        height=4,
        width=4,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(400000, 1770000, 10, 10),
    ) as ds:
        ds.write(np.stack([np.full((4, 4), vv), np.full((4, 4), vh)]).astype("float32"))
        if units:
            ds.units = units
    return str(path)


def _rvi(monkeypatch, path):
    async def resolve(*_a, **_k):
        return {"cog_url": path}

    monkeypatch.setattr(layer_lookup, "resolve_field_layer", resolve)
    return asyncio.run(
        layer_lookup.rvi_from_sar_cog(
            "f1",
            "latest",
            layers={},
            field_layers={},
            tenant_getter=lambda: "t",
            logger=logging.getLogger("sar"),
            object_store_module=SimpleNamespace(to_gdal_path=lambda url: url),
        )
    )


def _radar_day(monkeypatch, tmp_path, **files):
    """``/v1/indices`` for a day whose store rows are ``files``: a unit, or None for a file that
    is not there, or "corrupt"."""
    import db_persist
    import ndvi_revision
    from routers import observability

    rows = {}
    for index, state in files.items():
        path = tmp_path / f"{index}.tif"
        if state == "corrupt":
            path.write_bytes(b"II*\0 this was a GeoTIFF")
        elif state:
            _sar_cog(path, VV, VH, (state, state))
        rows[index] = {"cog_url": path.as_uri(), "acquisition_date": "2026-01-03"}

    async def fetch(field, index, date=None, **kw):
        if index in rows:
            return dict(rows[index])
        if kw.get("confirm_absence"):
            raise ndvi_revision.NoReadyNativeAsset
        return None

    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    monkeypatch.setattr(observability, "AGENT_TOKEN", "service")
    monkeypatch.setattr(observability, "LAYERS", {})
    monkeypatch.setattr(observability, "FIELD_LAYERS", {})
    return asyncio.run(
        observability.field_indices(
            "f1", date="latest", indices="rvi", cloud_cover=None, x_agent_token="service"
        )
    )


@pytest.mark.parametrize("rvi", [None, "corrupt"])
def test_an_unreadable_rvi_image_leaves_the_radar_image_to_answer(monkeypatch, tmp_path, rvi):
    answer = _radar_day(monkeypatch, tmp_path, rvi=rvi, sar="linear")
    assert answer["rvi"] == pytest.approx(EXPECTED, abs=1e-4) and answer["real_data"] is True
    assert "unavailable" not in answer


@pytest.mark.parametrize(
    "files", [{"rvi": None}, {"sar": None}, {"rvi": None, "sar": None}, {"sar": "corrupt"}]
)
def test_radar_images_that_cannot_be_read_are_named(monkeypatch, tmp_path, files):
    answer = _radar_day(monkeypatch, tmp_path, **files)
    assert (answer["rvi"], answer["real_data"]) == (None, False)
    assert answer["unavailable"] == {"rvi": "raster_image_unreadable"}
    assert "raster_image_unreadable" in answer["note"]


@pytest.mark.parametrize("held", [False, True])
def test_a_radar_image_the_store_cannot_confirm_gives_no_figure(monkeypatch, tmp_path, held):
    """``held``: this worker has read it before, and it may have been withdrawn since."""
    import db_persist
    from fastapi import HTTPException
    from routers import observability

    async def down(*_a, required=False, **_k):
        if required:
            raise ConnectionError("store down")
        return None

    if held:
        assert _radar_day(monkeypatch, tmp_path, rvi="linear")["rvi"] is not None
    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(db_persist, "fetch_latest_asset", down)
    monkeypatch.setattr(observability, "AGENT_TOKEN", "service")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            observability.field_indices(
                "f1", date="latest", indices="rvi", cloud_cover=None, x_agent_token="service"
            )
        )
    assert (exc.value.status_code, exc.value.detail) == (503, "raster_lookup_failed")


def test_a_day_without_a_radar_image_names_none(monkeypatch, tmp_path):
    answer = _radar_day(monkeypatch, tmp_path)
    assert answer["rvi"] is None and "unavailable" not in answer


def test_sar_cog_without_declared_unit_is_refused(monkeypatch, tmp_path):
    assert _rvi(monkeypatch, _sar_cog(tmp_path / "u.tif", VV, VH)) is None


def test_sar_cog_declared_linear_or_db_gives_the_same_rvi(monkeypatch, tmp_path):
    linear = _rvi(monkeypatch, _sar_cog(tmp_path / "l.tif", VV, VH, ("linear", "linear")))
    db = _rvi(
        monkeypatch,
        _sar_cog(tmp_path / "d.tif", 10 * np.log10(VV), 10 * np.log10(VH), ("dB", "dB")),
    )
    assert linear == pytest.approx(EXPECTED, abs=1e-4)
    assert db == pytest.approx(EXPECTED, abs=1e-4)
