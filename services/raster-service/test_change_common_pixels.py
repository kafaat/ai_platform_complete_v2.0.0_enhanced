"""The change between two images is drawn from the pixels both of them measured.

Averaging each image over its own pixels compares two parts of the ground: in the case below no
pixel changed, a cloud covers another part of the field on each day, and the map used to show the
crop failing in every cell.
"""

import numpy as np
import pytest
import raster_field_coverage as cover
import rasterio
import routers.fields as fields
from raster_api_models import FieldChangeRequest
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit

A, B = "2026-01-01", "2026-02-01"
NAN = float("nan")


def field_of_two_crops(side=80):
    """Alternate stripes of a strong and a weak crop, each five pixels wide."""
    strong = (np.arange(side) // 5) % 2 == 0
    return np.tile(np.where(strong, 0.8, 0.2), (side, 1)), np.tile(strong, (side, 1))


@pytest.fixture
def compare(tmp_path, monkeypatch):
    import layer_lookup
    import object_store

    layers = {}

    def save(day, pixels, *, nodata=-9999.0, driver="GTiff", size=1.0, index="ndvi", **profile):
        pixels = np.asarray(pixels, dtype="float32")
        path = tmp_path / f"{day}-{len(layers)}.tif"
        with rasterio.open(
            path,
            "w",
            driver=driver,
            height=pixels.shape[0],
            width=pixels.shape[1],
            count=1,
            dtype="float32",
            nodata=nodata,
            crs="EPSG:32638",
            transform=from_origin(500000, 1500000, size, size),
            **profile,
        ) as out:
            out.write(pixels if nodata is None else np.where(np.isnan(pixels), nodata, pixels), 1)
        layers[day] = dict(
            cog_url=path.as_uri(),
            field_id="f",
            geometry_revision=3,
            cloud_pct=0.0,
            valid_pixel_ratio=0.8,
            field_coverage={"valid_pixel_ratio": 0.8},
            source_format="geotiff",
        )
        return path

    async def read(field_id, index, date, grid, *, required):
        assert required is True
        return layer_lookup.grid_from_cog(layers[date], index, date, grid, object_store)

    monkeypatch.setattr(fields, "_require_service_token", lambda token: None)
    monkeypatch.setattr(fields, "_real_field_grid", read)

    async def run(grid=16, index="ndvi"):
        request = FieldChangeRequest(index=index, date_a=A, date_b=B, grid=grid)
        return await fields.field_change("f", request, x_agent_token="ok")

    run.save, run.layers = save, layers
    return run


async def test_clouds_over_different_parts_do_not_make_a_failing_crop(compare):
    crop, strong = field_of_two_crops()
    rows = np.arange(80)[:, None] % 5
    # Each day one part of every cell is under cloud: of the weak crop first, then the strong.
    compare.save(A, np.where(~strong & (rows < 2), NAN, crop))
    compare.save(B, np.where(strong & (rows < 2), NAN, crop))
    out = await compare(grid=8)
    assert out["status"] == "assessed" and out["valid_pixels"] == 64
    assert {v for row in out["delta_grid"] for v in row} == {0.0}
    assert out["degraded_pct"] == out["improved_pct"] == 0.0


async def test_a_cell_both_images_hardly_share_has_no_change(compare):
    crop, _ = field_of_two_crops(20)
    a, b = crop.copy(), crop - 0.1
    a[:10, :10][:, 4:] = NAN  # shares 2 columns of the 10 that either measured
    b[:10, :10][:, :2] = NAN
    b[10:, :10][:, :5] = NAN  # shares half of them
    b[10:, 10:][:, :6] = NAN  # shares less than half
    compare.save(A, a)
    compare.save(B, b)
    out = await compare(grid=2)
    assert out["delta_grid"] == [[None, -0.1], [-0.1, None]]
    assert out["valid_pixels"] == 2 and out["coverage_pct"] == 50.0


@pytest.mark.parametrize("broken", ["store", "image"])
async def test_a_store_that_fails_between_the_two_readings_is_an_outage(
    compare, monkeypatch, broken
):
    from fastapi import HTTPException
    from object_store import StoreUnavailable

    crop, _ = field_of_two_crops(20)
    compare.save(A, crop)
    compare.save(B, crop - 0.1)

    def unread(*_args, **_kw):
        raise StoreUnavailable("synthetic") if broken == "store" else OSError("damaged")

    monkeypatch.setattr(cover, "open_image", unread)
    if broken == "image":
        out = await compare(grid=2)
        assert (out["status"], out["available"]) == ("not_assessable", False)
        return
    with pytest.raises(HTTPException) as refused:
        await compare(grid=2)
    assert (refused.value.status_code, refused.value.detail) == (503, "raster_lookup_failed")


async def test_a_cell_neither_image_measured_has_no_value(compare):
    """Its share of nothing is not half of it."""
    crop, _ = field_of_two_crops(20)
    crop[:10, :10] = NAN
    for day in (A, B):
        compare.save(day, crop)
    paths = [compare.layers[day]["cog_url"].removeprefix("file://") for day in (A, B)]
    for grid in cover.common_pixel_grids(*paths, 2, 2):
        assert grid[0][0] is None and None not in (grid[0][1], *grid[1])
    out = await compare(grid=2)
    assert out["delta_grid"] == [[None, 0.0], [0.0, 0.0]] and out["valid_pixels"] == 3


async def test_a_real_loss_under_a_partly_clouded_cell_is_kept(compare):
    crop, strong = field_of_two_crops()
    after = np.where(strong, 0.4, crop)
    after[::5] = NAN
    compare.save(A, crop)
    compare.save(B, after)
    out = await compare(grid=8)
    assert out["delta_grid"][0][0] == pytest.approx(-0.2, abs=1e-3)
    assert out["mean_delta"] == pytest.approx(-0.2, abs=1e-3)


async def test_a_pair_without_clouds_keeps_the_shown_values(compare):
    rng = np.random.default_rng(7)
    a, b = rng.uniform(0.1, 0.8, (2, 37, 53))
    compare.save(A, a)
    compare.save(B, b)
    out = await compare(grid=16)
    shown = [await fields._real_field_grid("f", "ndvi", day, 16, required=True) for day in (A, B)]
    expected = np.array(shown[1]["grid"]) - np.array(shown[0]["grid"])
    assert np.allclose(np.array(out["delta_grid"], dtype=float), expected, atol=1.1e-4)


async def test_thumbnails_inside_the_image_are_not_used(compare):
    """A stored overview is an average over the image's own pixels too."""
    crop, strong = field_of_two_crops(1280)
    rows = np.arange(1280)[:, None] % 5
    for day, hidden in ((A, ~strong), (B, strong)):
        path = compare.save(day, np.where(hidden & (rows < 2), NAN, crop), driver="GTiff")
        with rasterio.open(path, "r+") as image:
            image.build_overviews([2, 4, 8], rasterio.enums.Resampling.average)
    out = await compare(grid=8)
    assert {v for row in out["delta_grid"] for v in row} == {0.0}


@pytest.mark.parametrize("side", [960, 1024, 2048, 5120])
async def test_crop_rows_are_not_a_change_at_any_width(compare, side):
    """The same rows one pixel over: the field did not change. Every second or fifth pixel of a
    wide image falls on the rows of one day and beside them on the other."""
    rows = np.where(np.arange(side) % 2 == 0, 0.8, 0.2)
    compare.save(A, np.tile(rows, (16, 1)))
    compare.save(B, np.tile(rows[::-1], (16, 1)))
    out = await compare(grid=8)
    assert out["valid_pixels"] == 64
    assert {v for row in out["delta_grid"] for v in row} == {0.0}, out["delta_grid"][0]
    compare.save(B, np.tile(rows[::-1] - 0.1, (16, 1)))
    out = await compare(grid=8)
    assert {v for row in out["delta_grid"] for v in row} == {-0.1}, "a real loss is still told"


@pytest.mark.parametrize(("shared", "told"), [(4, False), (5, True)])
async def test_the_shared_part_of_a_cell_is_counted_on_every_pixel(compare, shared, told):
    """Of every ten columns of a wide image, both days measured four, or five."""
    column = np.arange(2560) % 10
    crop = np.full((16, 2560), 0.6)
    compare.save(A, np.where(column < shared, crop, NAN))
    compare.save(B, crop)
    out = await compare(grid=8)
    assert {v for row in out["delta_grid"] for v in row} == ({0.0} if told else {None})


async def test_the_strips_an_image_is_read_in_do_not_show(compare, monkeypatch):
    """Two pixel sizes, clouds, and strips that end inside a cell and inside a coarse pixel."""
    rng = np.random.default_rng(3)
    fine, coarse = rng.uniform(0.1, 0.8, (90, 70)), rng.uniform(0.1, 0.8, (45, 35))
    fine[rng.uniform(size=fine.shape) < 0.2] = NAN
    compare.save(A, fine, size=1.0)
    compare.save(B, coarse, size=2.0)
    whole = await compare(grid=8)
    monkeypatch.setattr(cover, "COMPARED_PIXELS_SIDE", 7)
    assert await compare(grid=8) == whole
    ground = np.repeat(np.repeat(coarse, 2, 0), 2, 1)
    cell = slice(0, 90 // 8), slice(0, 70 // 8)  # its whole pixels; the rest is a fraction of one
    near = np.nanmean(np.where(np.isnan(fine), NAN, ground - fine)[cell])
    assert whole["delta_grid"][0][0] == pytest.approx(near, abs=0.05)


async def test_images_of_two_pixel_sizes_are_compared_over_the_same_ground(compare):
    fine = np.repeat(np.repeat([[0.8, 0.2], [0.4, 0.6]], 8, 0), 8, 1)
    coarse = np.repeat(np.repeat([[0.7, 0.2], [0.4, 0.6]], 4, 0), 4, 1)
    fine[0:8, 0:2] = NAN
    compare.save(A, fine, size=1.0)
    compare.save(B, coarse, size=2.0)
    out = await compare(grid=2)
    assert out["delta_grid"] == [[-0.1, 0.0], [0.0, 0.0]]


@pytest.mark.parametrize("bad", [-9999.0, NAN, float("inf"), 1.5])
async def test_a_pixel_that_is_no_measurement_is_left_out_of_both(compare, bad):
    """Undeclared fill and values outside NDVI's range would move the average of a cell."""
    a = np.full((4, 4), 0.6)
    b = np.full((4, 4), 0.6)
    a[0, 0], b[0, 0] = bad, 0.1
    compare.save(A, a, nodata=None)
    compare.save(B, b, nodata=None)
    out = await compare(grid=2)
    assert out["delta_grid"] == [[0.0, 0.0], [0.0, 0.0]]


async def test_an_image_s_own_mask_does_not_turn_its_empty_value_into_a_measurement(compare):
    """A file may carry both; GDAL then reports the mask alone and the empty value as a reading."""
    crop, strong = field_of_two_crops(20)
    after = np.where(strong, 0.0, crop)
    paths = compare.save(A, crop, nodata=0.0), compare.save(B, after, nodata=0.0)
    for path in paths:
        with rasterio.open(path, "r+") as out:
            out.write_mask(np.full(crop.shape, 255, dtype="uint8"))
    out = await compare(grid=2)
    assert {v for row in out["delta_grid"] for v in row} == {0.0}


async def test_the_ndvi_range_is_not_asked_of_another_index(compare):
    compare.save(A, np.full((4, 4), 1.5))
    compare.save(B, np.full((4, 4), 2.0))
    out = await compare(grid=2, index="msi")
    assert out["delta_grid"] == [[0.5, 0.5], [0.5, 0.5]] and out["degraded_pct"] == 100.0


async def test_images_that_cannot_be_read_again_give_no_change(compare, monkeypatch):
    crop, _ = field_of_two_crops(20)
    compare.save(A, crop)
    compare.save(B, crop - 0.3)
    real = cover.common_pixel_grids

    def lost(path_a, path_b, *args, **kwargs):
        return real(path_a, path_b + ".gone", *args, **kwargs)

    monkeypatch.setattr(cover, "common_pixel_grids", lost)
    out = await compare(grid=2)
    assert out["available"] is False and out["status"] == "not_assessable"
    assert out["reason_codes"] == ["change_source_pixels_unavailable"]
    assert out["mean_delta"] is None and out["delta_grid"] == [[None, None], [None, None]]
    assert "غيوم" not in out["interpretation_ar"] and "قراءة" in out["interpretation_ar"]


async def test_a_grid_that_does_not_name_its_image_gives_no_change(compare, monkeypatch):
    crop, _ = field_of_two_crops(20)
    compare.save(A, crop)
    compare.save(B, crop - 0.3)
    read = fields._real_field_grid

    async def unnamed(field_id, index, date, grid, *, required):
        assert required is True
        found = await read(field_id, index, date, grid, required=required)
        if date == B:
            found["indicator_product"]["provenance"]["source_uri"] = None
        return found

    monkeypatch.setattr(fields, "_real_field_grid", unnamed)
    out = await compare(grid=2)
    assert out["reason_codes"] == ["change_source_pixels_unavailable"]


async def test_a_grid_of_other_rows_than_columns_keeps_its_shape(tmp_path):
    """The rows and columns come from the shown grid; a field need not be square on it."""
    import field_pair_review

    crop = np.tile([[0.2], [0.4], [0.6]], (4, 40)).astype("float32")
    path = tmp_path / "wide.tif"
    shape = {"height": 12, "width": 40, "count": 1, "dtype": "float32"}
    with rasterio.open(path, "w", driver="GTiff", crs="EPSG:32638", **shape) as out:
        out.write(crop, 1)
    named = {"indicator_product": {"provenance": {"source_uri": path.as_uri()}}}
    grid = named | {"grid": [[0.0] * 5 for _ in range(12)]}
    request = FieldChangeRequest(index="ndvi", date_a=A, date_b=B, grid=16)
    before, after = field_pair_review._common_pixels(request, grid, grid)
    assert before == after and [len(before), len(before[0])] == [12, 5]
    assert [row[0] for row in before[:4]] == pytest.approx([0.2, 0.4, 0.6, 0.2])


async def test_the_pixels_held_of_a_large_image_are_bounded(compare, monkeypatch):
    """Memory follows the bound, not the image."""
    monkeypatch.setattr(cover, "COMPARED_PIXELS_SIDE", 96)
    crop, _ = field_of_two_crops(640)
    compare.save(A, crop)
    compare.save(B, crop - 0.1)
    asked = []

    class Window(rasterio.windows.Window):
        def __init__(self, left, top, width, height):
            asked.append(max(width, height))
            super().__init__(left, top, width, height)

    monkeypatch.setattr(rasterio.windows, "Window", Window)
    paths = [uri.removeprefix("file://") for uri in (compare.layers[d]["cog_url"] for d in (A, B))]
    before, after = cover.common_pixel_grids(*paths, 8, 8)
    assert np.allclose(np.subtract(after, before), -0.1)
    assert max(asked) == 96 and len(asked) >= 2 * (640 // 96) ** 2


async def test_a_coarser_image_weighs_by_its_ground_under_each_finer_pixel(tmp_path):
    """Three columns over seven: each is a third of the ground, not 2, 3 and 2 pixels of it."""
    fine, coarse = tmp_path / "fine.tif", tmp_path / "coarse.tif"
    for path, row in ((fine, [0.5] * 7), (coarse, [0.0, 0.7, 0.0])):
        shape = {"height": 1, "width": len(row), "count": 1, "dtype": "float32"}
        with rasterio.open(path, "w", driver="GTiff", nodata=NAN, **shape) as out:
            out.write(np.array([row], dtype="float32"), 1)
    before, after = cover.common_pixel_grids(str(fine), str(coarse), 1, 1)
    assert before == [[0.5]] and after == [[0.2333]]
