"""Count valid native output pixels against a tenant-owned, versioned field boundary."""

import logging

from object_store import open_to_decide

logger = logging.getLogger("raster-service")

MAX_NATIVE_PIXELS = 16777216


def _native_cells(src, geom):
    """Which cells of the image belong to the field, decided once on the image's own grid.

    A boundary corner that falls exactly on a pixel centre goes to either side depending on the
    window it is rasterised in, so the same image counted differently from one window to another.
    None for an image too large to hold a whole mask: its windows decide, as before.
    """
    from rasterio.features import geometry_mask

    if src.width * src.height > MAX_NATIVE_PIXELS:
        return None
    return geometry_mask([geom], src.shape, src.transform, invert=True, all_touched=False)


def _take_native(inside, native, window, extent):
    """Replace the part of a window's mask that lies on the image by the image's own cells."""
    from rasterio.windows import intersect

    if native is None or not intersect(window, extent):
        return
    clip = window.intersection(extent)
    row, col = int(clip.row_off - window.row_off), int(clip.col_off - window.col_off)
    inside[row : row + int(clip.height), col : col + int(clip.width)] = native[clip.toslices()]


def measure_field_coverage(path, geometry, revision):
    """Include field cells beyond the source extent in the denominator.

    The ground grid is the output COG affine, extended when the COG covers only
    part of the field. Reading small windows limits memory use for large fields.
    """
    import numpy as np
    import rasterio
    from cog_writer import source_valid_mask, write_windows
    from raster_settings import RASTER_MAX_READ_BAND_PIXELS
    from rasterio.features import geometry_mask, geometry_window
    from rasterio.warp import transform_geom
    from rasterio.windows import Window, intersect
    from sar_rvi import read_rvi

    if type(revision) is not int or revision < 0 or not isinstance(geometry, dict):
        return None
    if geometry.get("type") == "Feature":
        geometry = geometry.get("geometry")
    if not geometry or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
        return None
    with rasterio.open(path) as src:
        if src.crs is None or src.count not in (1, 2, 3, 4):
            return None
        geom = transform_geom("EPSG:4326", src.crs, geometry)
        field = geometry_window(src, [geom], boundless=True)
        if field.width * field.height > RASTER_MAX_READ_BAND_PIXELS:
            return None
        extent = Window(0, 0, src.width, src.height)
        native = _native_cells(src, geom)
        field_pixels = valid_pixels = 0
        for tile in write_windows(int(field.height), int(field.width)):
            window = Window(
                field.col_off + tile.col_off, field.row_off + tile.row_off, tile.width, tile.height
            )
            inside = geometry_mask(
                [geom],
                (int(tile.height), int(tile.width)),
                src.window_transform(window),
                invert=True,
                all_touched=False,
            )
            _take_native(inside, native, window, extent)
            field_pixels += int(inside.sum())
            if not inside.any() or not intersect(window, extent):
                continue
            overlap = window.intersection(extent)
            x = int(overlap.col_off - window.col_off)
            y = int(overlap.row_off - window.row_off)
            inside_overlap = inside[y : y + int(overlap.height), x : x + int(overlap.width)]
            if src.count == 1:
                samples = src.read(1, window=overlap, masked=True)
                valid = ~np.ma.getmaskarray(samples) & np.isfinite(samples.data)
            elif src.count == 2:
                # A radar pair: valid is a pixel that gives the index a value.
                rvi = read_rvi(src, overlap)
                if rvi is None:
                    return None
                valid = np.isfinite(rvi)
            else:
                valid = source_valid_mask(src, overlap)
            valid_pixels += int((inside_overlap & valid).sum())
    if not field_pixels:
        return None
    return {
        "geometry_revision": revision,
        "denominator": "field_pixel_centres",
        "field_pixels": field_pixels,
        "valid_pixels": valid_pixels,
        "valid_pixel_ratio": valid_pixels / field_pixels,
    }


async def for_published_asset(req, stats, meta):
    """Bind the measurement to the saved geometry, never a client-supplied clip."""
    import db_persist

    path = (stats.get("cog") or {}).get("path")
    if (
        not path
        or not getattr(req, "tenant_id", None)
        or not (meta.get("spatial_sampling") or {}).get("output_pixel_size_m")
    ):
        return None
    try:
        saved = await db_persist.fetch_field_geometry_with_revision(req.field_id, req.tenant_id)
        if not saved:
            return None
        revision = saved.get("revision")
        requested_revision = getattr(req, "geometry_revision", None)
        if requested_revision is not None and revision != requested_revision:
            return None
        return measure_field_coverage(path, saved.get("geometry"), revision)
    except Exception as exc:
        # Missing coverage metadata must not invalidate an otherwise usable asset.
        logger.warning("field coverage unavailable for %s: %s", req.field_id, type(exc).__name__)
        return None


def _known_revision(value) -> bool:
    return type(value) is int and value >= 0


def align_scenes_to_field_grid(scenes, geometry=None, revision=None):
    """Resample each scene COG onto one fixed field grid for the common valid mask.

    The grid is the earliest readable scene's CRS and pixel size. With the saved field
    geometry it spans the field window (``geometry_window``, boundless) and the field mask
    is the pixel centres inside the boundary, as in ``measure_field_coverage``. Without it
    the grid is that scene's extent and the field mask is the union of the scenes' valid
    pixels (declared as ``scene_valid_union``). Each scene is read masked (nodata, internal
    mask and non-finite values are invalid) and resampled with nearest neighbour, so an
    already aligned scene is copied unchanged. Blocking: call via ``run_raster_io``.

    All scenes must be cut with one boundary revision: the saved boundary's, or, when that is
    not known (no history row, database unavailable), the newest scene's. A polygon whose
    revision is not known says nothing about the boundary of older images, so it is not used
    then. A scene that states another revision, or none, is excluded with its reason.
    """
    import numpy as np
    from raster_settings import RASTER_MAX_READ_BAND_PIXELS
    from rasterio.features import geometry_mask, geometry_window
    from rasterio.warp import Resampling, reproject, transform_geom
    from rasterio.windows import Window

    if isinstance(geometry, dict) and geometry.get("type") == "Feature":
        geometry = geometry.get("geometry")
    if not isinstance(geometry, dict) or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
        geometry = None
    order = sorted(range(len(scenes)), key=lambda i: str(scenes[i].get("datetime") or ""))
    out = [
        {"datetime": sc.get("datetime"), "scene_id": sc.get("scene_id"), "values": None}
        for sc in scenes
    ]
    revision_basis = "saved_field_revision"
    if not _known_revision(revision):
        geometry, revision_basis = None, "newest_scene_revision"
        # An image its caller refused does not decide which of the others can be compared.
        stated = [
            scenes[i].get("geometry_revision")
            for i in reversed(order)
            if not scenes[i].get("excluded_reason")
        ]
        revision = next((r for r in stated if _known_revision(r)), None)
    grid = None
    for i in order:
        sc = scenes[i]
        if sc.get("excluded_reason"):  # the caller's own, such as an image the gate refused
            out[i]["excluded_reason"] = sc["excluded_reason"]
            continue
        scene_revision = sc.get("geometry_revision")
        # A scene that does not say which boundary it was cut with may be cut with another.
        if not _known_revision(scene_revision):
            out[i]["excluded_reason"] = "geometry_revision_unknown"
            continue
        if scene_revision != revision:
            out[i]["excluded_reason"] = "geometry_revision_mismatch"
            continue
        if not sc.get("path"):
            out[i]["excluded_reason"] = "source_asset_unknown"
            continue
        try:
            with open_to_decide(sc["path"]) as src:
                if src.crs is None:
                    out[i]["excluded_reason"] = "scene_crs_unknown"
                    continue
                if src.width * src.height > RASTER_MAX_READ_BAND_PIXELS:
                    out[i]["excluded_reason"] = "scene_too_large"
                    continue
                if grid is None:
                    if geometry is not None:
                        geom = transform_geom("EPSG:4326", src.crs, geometry)
                        window = geometry_window(src, [geom], boundless=True)
                    else:
                        geom, window = None, Window(0, 0, src.width, src.height)
                    shape = (int(window.height), int(window.width))
                    if shape[0] * shape[1] * len(scenes) > RASTER_MAX_READ_BAND_PIXELS // 4:
                        return {"error": "field_grid_too_large"}
                    transform = src.window_transform(window)
                    field_mask = (
                        geometry_mask([geom], shape, transform, invert=True, all_touched=False)
                        if geom is not None
                        else None
                    )
                    if geom is not None:
                        extent = Window(0, 0, src.width, src.height)
                        _take_native(field_mask, _native_cells(src, geom), window, extent)
                    grid = {
                        "crs": src.crs.to_string(),
                        "transform": list(transform)[:6],
                        "rows": shape[0],
                        "cols": shape[1],
                        "crs_obj": src.crs,
                        "transform_obj": transform,
                    }
                band = src.read(1, masked=True)
                data = band.astype("float32").filled(np.nan)
                if src.nodata is not None:
                    data[data == src.nodata] = np.nan
                data[~np.isfinite(data)] = np.nan
                dst = np.full((grid["rows"], grid["cols"]), np.nan, dtype="float32")
                reproject(
                    source=data,
                    destination=dst,
                    src_transform=src.transform,
                    src_crs=src.crs,
                    dst_transform=grid["transform_obj"],
                    dst_crs=grid["crs_obj"],
                    src_nodata=np.nan,
                    dst_nodata=np.nan,
                    resampling=Resampling.nearest,
                )
                out[i]["values"] = dst
        except ConnectionError:
            raise  # the store did not say whether the scene can be read
        except Exception as exc:  # noqa: BLE001 — one unreadable scene is excluded, not fatal
            logger.warning("common mask: scene unreadable (%s)", type(exc).__name__)
            out[i]["excluded_reason"] = "scene_unreadable"
    if grid is None or all(sc["values"] is None for sc in out):
        reasons = {sc.get("excluded_reason") for sc in out}
        return {"error": (reasons.pop() if len(reasons) == 1 else None) or "no_readable_scene"}
    basis = "saved_field_geometry"
    if field_mask is None:
        basis = "scene_valid_union"
        field_mask = np.zeros((grid["rows"], grid["cols"]), dtype=bool)
        for sc in out:
            if sc["values"] is not None:
                field_mask |= np.isfinite(sc["values"])
    grid = {k: v for k, v in grid.items() if not k.endswith("_obj")}
    return {
        "scenes": out,
        "field_mask": field_mask,
        "field_mask_basis": basis,
        "geometry_revision": revision,
        "geometry_revision_basis": revision_basis,
        "grid": grid,
    }


# Upper bound on one tile held at once, never a sampling resolution.
COMPARED_PIXELS_SIDE = 512
CELL_COMMON_SHARE = 0.5


def _axis_tiles(first, second, cells):
    """Split at every pixel and cell boundary in integer units of a common axis."""
    import math

    import numpy as np

    length = math.lcm(first, second, cells)
    steps = (length // first, length // second, length // cells)
    left = 0
    while left < length:
        parts = []
        while left < length and len(parts) < COMPARED_PIXELS_SIDE:
            i, j, k = (left // step for step in steps)
            right = min((i + 1) * steps[0], (j + 1) * steps[1], (k + 1) * steps[2])
            parts.append((i, j, k, right - left))
            left = right
        a, b, cell, widths = zip(*parts, strict=True)
        yield np.array(a), np.array(b), np.array(cell), np.asarray(widths, dtype="float64")


def _native_intersections(src, y, x, bounds):
    import numpy as np
    from rasterio.windows import Window

    window = Window(int(x[0]), int(y[0]), int(x[-1] - x[0] + 1), int(y[-1] - y[0] + 1))
    pixels = src.read(1, window=window, masked=True).astype("float32").filled(np.nan)
    if src.nodata is not None:
        pixels[pixels == np.float32(src.nodata)] = np.nan
    pixels = pixels[np.ix_(y - y[0], x - x[0])]
    valid = np.isfinite(pixels)
    if bounds is not None:
        valid &= (pixels >= bounds[0]) & (pixels <= bounds[1])
    return pixels, valid


def common_pixel_grids(path_a, path_b, rows, cols, *, bounds=None):
    """Average over common measured ground, retaining at least half the measured union.

    As before, the caller establishes matching ground extents. Read native windows only:
    neither overview averages nor nearest-neighbour samples preserve the common mask.
    Blocking I/O belongs on the raster worker.
    """
    import numpy as np

    if rows < 1 or cols < 1:
        raise ValueError("positive grid dimensions required")
    totals = np.zeros((4, rows, cols), dtype="float64")
    with (
        open_to_decide(path_a, OVERVIEW_LEVEL="NONE") as a,
        open_to_decide(path_b, OVERVIEW_LEVEL="NONE") as b,
    ):
        across = list(_axis_tiles(a.width, b.width, cols))
        for ay, by, cy, dy in _axis_tiles(a.height, b.height, rows):
            for ax, bx, cx, dx in across:
                pa, va = _native_intersections(a, ay, ax, bounds)
                pb, vb = _native_intersections(b, by, bx, bounds)
                both = va & vb
                area = dy[:, None] * dx
                values = (np.where(both, pa, 0), np.where(both, pb, 0), both, va | vb)
                width = int(cx[-1] - cx[0] + 1)
                ids = ((cy - cy[0])[:, None] * width + (cx - cx[0])).ravel()
                for total, value in zip(totals, values, strict=True):
                    sums = np.bincount(ids, weights=(area * value).ravel())
                    total[cy[0] : cy[-1] + 1, cx[0] : cx[-1] + 1] += sums.reshape(-1, width)
    sa, sb, common, either = totals
    # Areas of very large images of unlike sizes are rounded: exactly half stays half.
    kept = (common > 0) & (common >= CELL_COMMON_SHARE * either * (1 - 1e-9))
    return tuple(
        [
            [round(float(v), 4) if ok else None for v, ok in zip(row, oks, strict=True)]
            for row, oks in zip(mean, kept, strict=True)
        ]
        for mean in (np.divide(s, common, out=np.zeros_like(s), where=kept) for s in (sa, sb))
    )
