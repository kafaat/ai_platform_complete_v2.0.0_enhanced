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


def test_only_a_pair_of_bands_with_a_unit_on_both_is_radar(tmp_path):
    def read(count, units=None, tags=None):
        path = _sar_cog(tmp_path / f"{count}{units}{tags}.tif", VV, VH, units)
        if tags or count == 3:
            with rasterio.open(path) as src:
                profile, bands = {**src.profile, "count": count}, src.read()
            with rasterio.open(path, "w", **profile) as dst:
                for band in range(1, count + 1):
                    dst.write(bands[(band - 1) % 2], band)
                    dst.update_tags(band, **({"units": tags[band - 1]} if tags else {}))
                if units:
                    dst.units = (*units, units[0])[:count]
        with rasterio.open(path) as src:
            rvi = sar_rvi.read_rvi(src)
        return None if rvi is None else float(np.nanmean(rvi))

    linear = ("linear", "linear")
    expected = read(2, linear)
    assert expected is not None and np.isfinite(expected)
    assert read(2, tags=linear) == expected  # declared in the tags
    assert read(3, linear) is None
    assert read(2, ("linear", "db")) is None
    assert read(2, tags=("linear", "")) is None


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
            run_raster_io=asyncio.to_thread,
        )
    )


def test_sar_cog_without_declared_unit_is_refused(monkeypatch, tmp_path):
    mean, evidence = _rvi(monkeypatch, _sar_cog(tmp_path / "u.tif", VV, VH))
    assert mean is None
    assert evidence["sufficient"] is False
    assert evidence["reasons"] == ["radar_image_gives_no_mean"]


def test_no_radar_image_has_no_evidence(monkeypatch):
    assert _rvi(monkeypatch, None, other=None) == (None, None)


def test_sar_cog_declared_linear_or_db_gives_the_same_rvi(monkeypatch, tmp_path):
    linear, _ = _rvi(monkeypatch, _sar_cog(tmp_path / "l.tif", VV, VH, ("linear", "linear")))
    db, evidence = _rvi(
        monkeypatch,
        _sar_cog(tmp_path / "d.tif", 10 * np.log10(VV), 10 * np.log10(VH), ("dB", "dB")),
    )
    assert linear == pytest.approx(EXPECTED, abs=1e-4)
    assert db == pytest.approx(EXPECTED, abs=1e-4)
    assert evidence["sufficient"] is True


def test_a_radar_mean_stands_only_on_the_row_it_was_read_from(monkeypatch, tmp_path):
    """The row is asked for again after the pixels are read, and they are read off the loop."""
    import threading

    path = _sar_cog(tmp_path / "l.tif", VV, VH, ("linear", "linear"))
    order, read = [], layer_lookup._rvi_mean

    def mean(*args):
        order.append(("read", threading.current_thread() is threading.main_thread()))
        return read(*args)

    async def withdrawn(layer, requested):
        order.append((layer["cog_url"], requested))
        raise ConnectionError("raster_publication_changed")

    monkeypatch.setattr(layer_lookup, "_rvi_mean", mean)
    monkeypatch.setattr(layer_lookup, "confirm_after_read", withdrawn)
    with pytest.raises(ConnectionError):
        _rvi(monkeypatch, path)
    assert order == [("read", False), (path, "latest")]


OLD, NEW = "2026-07-16", "2026-07-23"


@pytest.mark.parametrize(
    ("rvi_day", "sar_day", "rvi_share", "sar_share", "answers", "sufficient"),
    [
        (OLD, NEW, 1.0, 1.0, "sar", True),
        # TEST_ONLY: one held in memory with its hour, the other from the store with its day alone.
        (f"{NEW}T07:20:00Z", NEW, 0.2, 1.0, "sar", True),
        (NEW, NEW, 1.0, 1.0, "rvi", True),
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
    assert evidence["observed_at"] == (rvi_day if answers == "rvi" else sar_day)[:10]


def test_the_other_image_of_the_day_answers_for_one_that_gives_no_mean(monkeypatch, tmp_path):
    good = _sar_cog(tmp_path / "good.tif", VV, VH, ("linear", "linear"))
    lost = str(tmp_path / "lost.tif")
    mean, evidence = _rvi(monkeypatch, None, rvi=_image(lost, NEW), sar=_image(good, NEW))
    assert mean == pytest.approx(EXPECTED, abs=1e-4) and evidence["sufficient"] is True
    # An image of an older day does not: its mean would pass for today's.
    mean, evidence = _rvi(monkeypatch, None, rvi=_image(good, OLD), sar=_image(lost, NEW))
    assert mean is None and evidence["reasons"] == ["radar_image_gives_no_mean"]
    # Neither can be read: what is said is about the approved one; alone, its own reason stays.
    small = _image(lost, NEW, 0.2)
    _, evidence = _rvi(monkeypatch, None, rvi=small, sar=_image(lost, NEW))
    assert evidence["reasons"] == ["radar_image_gives_no_mean"]
    _, evidence = _rvi(monkeypatch, None, sar=small)
    assert evidence["reasons"] == ["valid_pixel_share_below_minimum", "radar_image_gives_no_mean"]


def test_a_radar_pair_has_no_grid_of_the_index(tmp_path):
    """Its first band, the VV power, was read as the index, in numbers and on the map."""
    import tile_render
    from rasterio.warp import transform

    objects = SimpleNamespace(to_gdal_path=lambda url: url)
    layer = _image(_sar_cog(tmp_path / "s.tif", VV, VH, ("linear", "linear")), NEW)
    (lon,), (lat,) = transform("EPSG:32638", "EPSG:4326", [400020], [1769980])
    tile = (16, *tile_render._lonlat_to_tile(lon, lat, 16))
    for name in ("rvi", "RVI", "sar", "SAR"):
        assert layer_lookup.grid_from_cog(layer, name, NEW, 4, objects) is None
        assert tile_render.render_tile_png(layer["cog_url"], *tile, name) is None
        assert tile_render.render_cog_thumbnail_png(layer["cog_url"], name) is None
    # The refusal is of the radar index alone: another index may keep a mask in a second band.
    assert layer_lookup.grid_from_cog(layer, "ndvi", NEW, 4, objects)
    assert tile_render.render_tile_png(layer["cog_url"], *tile, "ndvi")
    assert tile_render.render_cog_thumbnail_png(layer["cog_url"], "ndvi")
    # An image of the index itself, in one band, keeps both.
    with rasterio.open(layer["cog_url"]) as src:
        profile = {**src.profile, "count": 1}
    single = str(tmp_path / "one.tif")
    with rasterio.open(single, "w", **profile) as dst:
        dst.write(np.full((1, 4, 4), 0.6, dtype="float32"))
    layer = _image(single, NEW)
    assert layer_lookup.grid_from_cog(layer, "rvi", NEW, 4, objects)["stats"]["mean"] == 0.6
    assert tile_render.render_tile_png(single, *tile, "rvi")
    assert tile_render.render_cog_thumbnail_png(single, "rvi")
    # A single band named SAR remains backscatter of unknown meaning, not RVI.
    assert layer_lookup.grid_from_cog(layer, "sar", NEW, 4, objects) is None
    assert tile_render.render_tile_png(single, *tile, "sar") is None
    assert tile_render.render_cog_thumbnail_png(single, "sar") is None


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
@pytest.mark.parametrize("asked", ["rvi", "SAR"])
def test_a_radar_mean_needs_the_share_every_index_needs(
    monkeypatch, tmp_path, measured, reasons, asked
):
    """It was served as real data from an image over a fifth of the field, and under the image's
    own name as the plain power of its first band."""
    from routers import observability

    path = _sar_cog(tmp_path / "s.tif", VV, VH, ("linear", "linear"))

    async def resolve(_field, index, _date, **_k):
        return {**_image(path, NEW), **measured} if index == "sar" else None

    monkeypatch.setattr(observability, "AGENT_TOKEN", "test-token")
    monkeypatch.setattr(observability, "resolve_field_layer", resolve)
    monkeypatch.setattr(layer_lookup, "resolve_field_layer", resolve)
    result = asyncio.run(
        observability.field_indices(
            "f1", date="latest", indices=asked, cloud_cover=None, x_agent_token="test-token"
        )
    )
    name = asked.lower()
    assert set(result["evidence"]) == {name}
    assert result["evidence_insufficient_reasons"] == reasons
    assert result["evidence_sufficient"] is result["real_data"] is (not reasons)
    if reasons:
        assert result[name] is None and result["field_valid_pixel_ratio"] is None
        assert result["withheld_values"] == {name: pytest.approx(EXPECTED, abs=1e-4)}
        assert result["note"].startswith("evidence_insufficient")
    else:
        assert result[name] == pytest.approx(EXPECTED, abs=1e-4)
        assert result["field_valid_pixel_ratio"] == 1.0
        assert result["observed_at"] == NEW


async def _with_ndvi(monkeypatch, radar, *, indices="ndvi,ndre,rvi", unread=()):
    """/v1/indices with a good NDVI, an NDRE over a fifth of the field, and this radar image."""
    from routers import observability

    clear = {
        "quality_score": 0.95,
        "cloud_pct": 5.0,
        "qa_mask_version": "sentinel2_scl/1",
        "cloud_mask_applied": True,
    }
    optical = {
        "ndvi": {**_image("ndvi", NEW), **clear},
        "ndre": {**_image("ndre", NEW, 0.2), **clear, "cloud_pct": 7.0},
    }

    async def resolve(_field, index, _date, **_k):
        return {**optical, "sar": radar}.get(index)

    def grid(layer, *_a):
        if layer["cog_url"] in unread:
            raise layer_lookup.CogReadFailure("synthetic")
        return {"stats": {"mean": {"ndvi": 0.6, "ndre": 0.3}[layer["cog_url"]]}, "grid": [[0.6]]}

    monkeypatch.setattr(observability, "AGENT_TOKEN", "test-token")
    monkeypatch.setattr(observability, "resolve_field_layer", resolve)
    monkeypatch.setattr(layer_lookup, "resolve_field_layer", resolve)
    monkeypatch.setattr(observability, "grid_from_cog", grid)
    return await observability.field_indices(
        "f1", date="latest", indices=indices, cloud_cover=None, x_agent_token="test-token"
    )


async def test_a_withheld_radar_mean_leaves_the_other_indices_as_they_were(monkeypatch, tmp_path):
    path = _sar_cog(tmp_path / "s.tif", VV, VH, ("linear", "linear"))
    result = await _with_ndvi(monkeypatch, {**_image(path, NEW, 0.2), "cloud_pct": 80.0})
    assert (result["ndvi"], result["ndre"], result["rvi"]) == (0.6, None, None)
    assert set(result["evidence"]) == {"ndvi", "ndre", "rvi"}
    assert result["withheld_values"] == {"ndre": 0.3, "rvi": pytest.approx(EXPECTED, abs=1e-4)}
    # Cloud written on a radar image says nothing about the sky over the optical ones.
    assert result["cloud_pct"] == 7.0 and result["field_valid_pixel_ratio"] == 1.0
    assert not (result["note"] or "").startswith("evidence_insufficient")


async def test_an_image_that_gives_no_mean_is_not_called_absent(monkeypatch, tmp_path):
    lost = _image(str(tmp_path / "lost.tif"), NEW)
    result = await _with_ndvi(monkeypatch, lost, indices="RVI")
    assert result["rvi"] is None and result["real_data"] is False
    assert result["evidence_insufficient_reasons"] == ["radar_image_gives_no_mean"]
    assert result["note"].startswith("evidence_insufficient") and "withheld_values" not in result
    absent = await _with_ndvi(monkeypatch, None, indices="rvi")
    assert absent["evidence_sufficient"] is None and "COG" in absent["note"]


async def test_an_unread_index_leaves_the_evidence_of_the_request_insufficient(monkeypatch):
    """The other index is approved, and it says nothing about the one that could not be read."""
    result = await _with_ndvi(monkeypatch, None, indices="ndvi,ndre", unread=("ndre",))
    assert result["ndvi"] == 0.6 and result["ndre"] is None
    assert result["evidence"]["ndvi"]["sufficient"] is True and "ndre" not in result["evidence"]
    assert result["evidence_sufficient"] is False
    assert result["evidence_insufficient_reasons"] == ["raster_image_unreadable"]
