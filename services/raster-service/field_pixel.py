"""One value of a field's own image, confirmed after it was read."""

from __future__ import annotations

from fastapi import HTTPException
from layer_lookup import confirm_after_read
from raster_field_runtime import (
    InvalidPixelSource,
    _pixel_quality,
    _read_index_pixel,
    object_store,
    run_raster_io,
    store_must_answer,
)


async def sample(layer, lon, lat):
    bounds = layer.get("bounds_4326")
    if bounds:
        minx, miny, maxx, maxy = [float(v) for v in bounds]
        if not (minx <= lon <= maxx and miny <= lat <= maxy):
            raise HTTPException(400, "النقطة خارج حدود الحقل/الطبقة")
    try:
        import rasterio  # noqa: F401 — توفّره شرط القراءة (503 صادق)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, "rasterio غير متوفر لقراءة قيمة البكسل") from e
    path = object_store.to_gdal_path(layer.get("cog_url") or layer.get("raster_url") or "")
    if not path or layer.get("image_unreadable"):
        raise HTTPException(404, "مصدر COG غير موجود")
    try:
        return await run_raster_io(_read_index_pixel, path, lon, lat)  # R9؛ None = nodata/مقنَّع
    except object_store.ImageMissing:
        raise
    except object_store.StoreUnavailable:
        raise HTTPException(503, "raster_store_unavailable") from None
    except InvalidPixelSource as exc:
        raise HTTPException(422, str(exc)) from exc
    except IndexError as exc:
        raise HTTPException(400, "النقطة خارج حدود الحقل/الطبقة") from exc
    except OSError:
        raise HTTPException(424, "raster_image_unreadable") from None
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, "تعذّرت قراءة قيمة البكسل") from e


async def missing_image_display(layer, date, lon, lat):
    """Allow one labelled display on confirmed absence, never on a read race or outage."""
    import db_persist
    import ndvi_revision

    scope = ndvi_revision.scope(layer)
    day = layer.get("acquisition_date")
    if not (layer.get("signed_ndvi_verified") and day and scope and layer.get("tenant_id")):
        raise HTTPException(404, "مصدر COG غير موجود")
    await run_raster_io(object_store.require_image_bucket, layer["cog_url"])

    async def lookup():
        return await db_persist.fetch_latest_asset(
            layer["field_id"],
            "ndvi",
            day,
            tenant_id=layer["tenant_id"],
            unreadable_signed_uri=layer["cog_url"],
            required=True,
        )

    prior = await lookup()
    if (
        not prior
        or prior.get("acquisition_date") != day
        or ndvi_revision.scope(prior) != scope
        or prior.get("cog_url") == layer["cog_url"]
        or prior.get("drone_image")
    ):
        raise HTTPException(404, "مصدر COG غير موجود")
    try:
        value = await sample(prior, lon, lat)
    except object_store.ImageMissing:
        raise HTTPException(404, "مصدر COG غير موجود") from None
    # Confirm the signed selection and the sampled row together, after raster I/O.
    if layer.get("_catalogue_version") and prior.get("_catalogue_version"):
        await db_persist.confirm_asset_versions([(layer, date)], display_prior=prior)
    else:
        if await lookup() != prior:
            raise ConnectionError("raster_publication_changed")
        await confirm_after_read(layer, date)
    return {**prior, "successor_unreadable": True}, value


async def answer(layer, field_id, out_index, date, lat, lon):
    layer = layer.copy()
    with store_must_answer():
        try:
            value = await sample(layer, lon, lat)
        except object_store.ImageMissing:
            layer, value = await missing_image_display(layer, date, lon, lat)
        else:
            await confirm_after_read(layer, date)
    acquired = layer.get("acquisition_date") or date
    base = {"field_id": field_id, "index": out_index, "date": acquired, "lat": lat, "lon": lon}
    if value is None:
        nodata = {"value": None, "valid": False, "reason": "nodata_or_masked"}
        if layer.get("successor_unreadable"):
            nodata["quality_reason"] = "successor_unreadable"
        return {**base, **nodata, "confidence": 0.0, "quality": "nodata"}
    quality = _pixel_quality(layer, float(value))
    return {
        **base,
        "value": float(value),
        "valid": True,
        "source": layer.get("source_format") or "raster",
        "confidence": quality["confidence"],
        "quality": quality["quality"],
        "quality_reason": quality["reason"],
        "cloud_pct": quality.get("cloud_pct"),
    }
