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


def _image(path, day, share=1.0):
    """A radar layer as the store gives it: no cloud share and no mask, ``share`` of the field."""
    return {
        "cog_url": path,
        "acquisition_date": day,
        "valid_pixel_ratio": share,
        "field_coverage": {"valid_pixel_ratio": share},
    }


def _rvi(monkeypatch, path, **images):
    """The mean and its evidence; ``path`` alone stands under both names of a radar image."""

    async def resolve(_field, index, _date, **_k):
        return images.get(index) if images else _image(path, "2026-07-23")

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


def test_sar_cog_without_declared_unit_is_refused(monkeypatch, tmp_path):
    assert _rvi(monkeypatch, _sar_cog(tmp_path / "u.tif", VV, VH)) == (None, None)


def test_sar_cog_declared_linear_or_db_gives_the_same_rvi(monkeypatch, tmp_path):
    linear, _ = _rvi(monkeypatch, _sar_cog(tmp_path / "l.tif", VV, VH, ("linear", "linear")))
    db, evidence = _rvi(
        monkeypatch,
        _sar_cog(tmp_path / "d.tif", 10 * np.log10(VV), 10 * np.log10(VH), ("dB", "dB")),
    )
    assert linear == pytest.approx(EXPECTED, abs=1e-4)
    assert db == pytest.approx(EXPECTED, abs=1e-4)
    assert evidence["sufficient"] is True


OLD, NEW = "2026-07-16", "2026-07-23"


@pytest.mark.parametrize(
    ("rvi_day", "sar_day", "rvi_share", "sar_share", "answers", "sufficient"),
    [
        (OLD, NEW, 1.0, 1.0, "sar", True),
        (NEW, OLD, 1.0, 1.0, "rvi", True),
        # The newer image answers for the field even when it can't be approved.
        (OLD, NEW, 1.0, 0.2, "sar", False),
        (NEW, NEW, 1.0, 0.2, "rvi", True),
        (NEW, NEW, 0.2, 1.0, "sar", True),
    ],
)
def test_the_newest_radar_image_answers_whatever_name_it_is_stored_under(
    monkeypatch, tmp_path, rvi_day, sar_day, rvi_share, sar_share, answers, sufficient
):
    units = ("linear", "linear")
    means = {"rvi": EXPECTED, "sar": round(4 * 0.03 / 0.13, 4)}
    mean, evidence = _rvi(
        monkeypatch,
        None,
        rvi=_image(_sar_cog(tmp_path / "rvi.tif", VV, VH, units), rvi_day, rvi_share),
        sar=_image(_sar_cog(tmp_path / "sar.tif", 0.1, 0.03, units), sar_day, sar_share),
    )
    assert mean == pytest.approx(means[answers], abs=1e-4)
    assert evidence["sufficient"] is sufficient


@pytest.mark.parametrize(
    ("measured", "reasons"),
    [
        ({}, []),
        (
            {"valid_pixel_ratio": 0.2, "field_coverage": {"valid_pixel_ratio": 0.2}},
            ["valid_pixel_share_below_minimum"],
        ),
        ({"field_coverage": None}, ["valid_pixel_share_not_measured"]),
        ({"successor_unreadable": True}, ["successor_unreadable"]),
    ],
)
def test_a_radar_mean_needs_the_share_every_index_needs(monkeypatch, tmp_path, measured, reasons):
    """It was served as real data from an image over a fifth of the field."""
    from routers import observability

    path = _sar_cog(tmp_path / "s.tif", VV, VH, ("linear", "linear"))

    async def resolve(_field, index, _date, **_k):
        return {**_image(path, NEW), **measured} if index == "sar" else None

    monkeypatch.setattr(observability, "AGENT_TOKEN", "test-token")
    monkeypatch.setattr(layer_lookup, "resolve_field_layer", resolve)
    result = asyncio.run(
        observability.field_indices(
            "f1", date="latest", indices="rvi", cloud_cover=None, x_agent_token="test-token"
        )
    )
    assert result["evidence_insufficient_reasons"] == reasons
    assert result["evidence_sufficient"] is result["real_data"] is (not reasons)
    if reasons:
        assert result["rvi"] is None and result["field_valid_pixel_ratio"] is None
        assert result["withheld_values"] == {"rvi": pytest.approx(EXPECTED, abs=1e-4)}
        assert result["note"].startswith("evidence_insufficient")
    else:
        assert result["rvi"] == pytest.approx(EXPECTED, abs=1e-4)
        assert result["field_valid_pixel_ratio"] == 1.0
