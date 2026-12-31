"""Read-only qualification bridge: ready raster owner row -> verified local Zarr.

This is NOT an alternative indicator engine, API, production store or scheduler.
It materializes the existing canonical scalar COG using local threaded Dask,
without changing any valid pixels or the canonical NoData mask,
and checks the owner's row/version again immediately before returning evidence.
Use only an isolated qualification fixture database/store and a new destination.
Optional heavy imports are kept inside the live operation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from datetime import date as iso_date
from pathlib import Path
from typing import Any

SCOPE = "PASS_SCOPED_READY_COG_TO_LOCAL_ZARR_NOT_PRODUCTION"
REMOTE_SCOPE = "PASS_SCOPED_DISPOSABLE_S3_READY_COG_TO_ZARR_NOT_PRODUCTION"
_CHUNK = 64
_MAX_PIXELS = 4_000_000
_MANIFEST = "manifest.json"


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inventory(root: Path) -> dict[str, str]:
    _need(root.is_dir() and not root.is_symlink(), "unsafe_zarr_root")
    files = {}
    for path in sorted(root.rglob("*")):
        _need(not path.is_symlink(), "zarr_symlink")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = _file_hash(path)
        else:
            _need(path.is_dir(), "zarr_non_regular_entry")
    _need(bool(files), "empty_zarr")
    return files


def verify_bundle(root: Path, expected_manifest_sha256: str) -> dict[str, Any]:
    """Verify a digest anchored in the receipt, not a self-trusted manifest."""
    _need(root.is_dir() and not root.is_symlink(), "unsafe_bundle_root")
    manifest_path = root / _MANIFEST
    _need(manifest_path.is_file() and not manifest_path.is_symlink(), "missing_manifest")
    _need(
        _file_hash(manifest_path) == expected_manifest_sha256,
        "manifest_digest_mismatch",
    )
    manifest = json.loads(manifest_path.read_text())
    _need(manifest["schema"] == "sahool.eo.ready_cog_zarr_qualification/1", "wrong_schema")
    _need(
        {path.name for path in root.iterdir()} == {_MANIFEST, "data.zarr"},
        "extra_bundle_entries",
    )
    _need(
        _inventory(root / "data.zarr") == manifest["chunk_files_sha256"],
        "zarr_chunk_digest_mismatch",
    )
    return manifest


def _source_path(uri: str, fixture_root: Path, store, *, remote_fixture_uri=None):
    """Local by default; an exact, fresh, disposable lab object is opt-in."""
    if remote_fixture_uri is not None:
        from scripts.ci.s3_minio_gdal_live_acceptance import validate_test_target

        _need(os.getenv("GEO_R17_REMOTE_READY_LIVE_REQUIRED") == "1", "remote_fixture_opt_in")
        endpoint = "http://127.0.0.1:" + os.getenv("S3_TEST_HOST_PORT", "")
        validate_test_target(endpoint, os.getenv("SAHOOL_S3_ACCEPTANCE_DISPOSABLE") == "1")
        _need(
            bool(
                re.fullmatch(r"sahool-s3-acceptance-[0-9a-f]{8}", os.getenv("S3_TEST_PROJECT", ""))
            )
            and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", os.getenv("S3_TEST_IMAGE_ID", ""))),
            "disposable_remote_fixture_identity",
        )
        _need(
            isinstance(remote_fixture_uri, str)
            and uri == remote_fixture_uri
            and bool(re.fullmatch(r"s3://geo-r14-[0-9a-f]{32}/synthetic/indicator\.tif", uri)),
            "remote_fixture_uri_mismatch",
        )
        bucket = uri.removeprefix("s3://").partition("/")[0]
        _need(
            getattr(store, "S3_BUCKET", None) == bucket
            and os.getenv("S3_BUCKET") == bucket
            and getattr(store, "S3_ENDPOINT", None) == endpoint
            and os.getenv("S3_ENDPOINT") == endpoint
            and getattr(store, "S3_ALLOW_FILE_FALLBACK", None) == "false"
            and os.getenv("S3_ALLOW_FILE_FALLBACK") == "false"
            and getattr(store, "S3_USE_SSL", None) == "false"
            and getattr(store, "S3_ALLOW_PLAINTEXT_LOOPBACK", None) == "true"
            and bool(os.getenv("S3_ACCESS_KEY"))
            and bool(os.getenv("S3_SECRET_KEY"))
            and getattr(store, "S3_ACCESS_KEY", None) == os.getenv("S3_ACCESS_KEY")
            and getattr(store, "S3_SECRET_KEY", None) == os.getenv("S3_SECRET_KEY"),
            "remote_fixture_store_mismatch",
        )
        return uri
    _need(uri.startswith("file://"), "unqualified_source_store")
    raw = Path(store.to_gdal_path(uri))
    root = fixture_root.resolve(strict=True)
    _need(root == fixture_root.absolute() and root.is_dir(), "unsafe_fixture_root")
    _need(
        raw.is_absolute() and ".." not in raw.parts and raw.is_relative_to(root),
        "outside_fixture_root",
    )
    # Reject symlinks before following the path, not just the final basename.
    current = root
    for part in raw.relative_to(root).parts:
        current /= part
        _need(not current.is_symlink(), "unsafe_fixture_link")
    path = raw.resolve(strict=True)
    _need(path == raw and path.is_file(), "outside_fixture_root")
    # Use the canonical owner's URI for version and read checks. No browser/source
    # supplied URL is accepted; only the already scoped database result.
    return uri


def _read_window(uri, version, store, row, col, height, width):
    import numpy as np
    from rasterio.windows import Window

    _need(store.version(uri) == version, "source_version_changed")
    with store.open_image(uri) as src:
        values = src.read(1, window=Window(col, row, width, height), masked=True)
        values = np.ma.asarray(values, dtype="float32")
        _need(
            not np.any(~np.ma.getmaskarray(values) & ~np.isfinite(np.ma.getdata(values))),
            "unmasked_nonfinite_pixel",
        )
        values = values.filled(np.nan)
    _need(store.version(uri) == version, "source_version_changed")
    return values


def _materialize(uri, root, store, *, identity, expected_valid_ratio):
    import cog_writer
    import dask
    import dask.array as da
    import numpy as np
    import xarray as xr
    from dask.callbacks import Callback

    seen = store.version(uri)
    source_sha = store.sha256(uri, seen)
    _need(store.version(uri) == seen, "source_version_changed")
    remote = uri.startswith("s3://")
    if not remote:
        _need(
            cog_writer.validate_cog(store.to_gdal_path(uri)).get("valid") is True,
            "unqualified_cog_layout",
        )
    _need(store.version(uri) == seen, "source_version_changed")
    with store.open_image(uri) as src:
        if remote:
            # Use the owner's conditional range reader and canonical COG layout
            # checks. Unlike validate_cog(path), no local file or /vsis3 mirror
            # is consulted. Ambiguous single-tile profiles fail closed.
            _need(
                src.profile.get("tiled") is True
                and (src.overviews(1) or src.shape == (1, 1))
                and not cog_writer._cog_layout_errors(src),
                "unqualified_cog_layout",
            )
        _need(src.count == 1 and src.crs is not None, "unsupported_scalar_cog")
        _need(src.dtypes == ("float32",), "unsupported_precision")
        height, width = src.shape
        _need(0 < int(height) * int(width) <= _MAX_PIXELS, "qualification_size_limit")
        crs = src.crs.to_wkt()
        affine = list(src.transform)[:6]
        units = src.units[0]
    _need(store.version(uri) == seen, "source_version_changed")
    # Identical operations to the archive's qualified scalar float32 Zarr v2
    # export, but consume the real owner's COG instead of reimplementing NDVI.
    # Each delayed task opens its own version-checked rasterio window.
    rows = []
    windows = []
    for y in range(0, height, _CHUNK):
        blocks = []
        for x in range(0, width, _CHUNK):
            h, w = min(_CHUNK, height - y), min(_CHUNK, width - x)
            windows.append((y, x, h, w))
            delayed = dask.delayed(_read_window)(uri, seen, store, y, x, h, w)
            blocks.append(da.from_delayed(delayed, shape=(h, w), dtype="float32"))
        rows.append(blocks)
    pixels = da.block(rows)
    array = xr.DataArray(
        pixels,
        dims=("row", "col"),
        coords={"row": np.arange(height), "col": np.arange(width)},
        name="indicator",
        attrs={
            "crs_wkt": crs,
            "affine": affine,
            "indicator": identity["indicator"],
            # Coordinate axes are pixel grid indices; affine/CRS are definitive.
            # Preserve unknown units honestly rather than making up a value.
            **({"units": units} if units is not None else {}),
        },
    )
    tasks = []
    with (
        dask.config.set(scheduler="threads", num_workers=4),
        Callback(pretask=lambda key, *_: tasks.append(key)),
    ):
        array.to_dataset().to_zarr(
            root / "data.zarr",
            mode="w-",
            consolidated=True,
            zarr_format=2,
            encoding={
                "indicator": {
                    "chunks": (_CHUNK, _CHUNK),
                    "_FillValue": np.float32(np.nan),
                }
            },
        )
    _need(bool(tasks), "dask_no_tasks")
    valid = 0
    with xr.open_zarr(root / "data.zarr", consolidated=True, chunks={}) as result:
        actual = result.indicator
        _need(isinstance(actual.data, da.Array), "not_lazy")
        _need(
            actual.dims == ("row", "col") and actual.shape == (height, width),
            "wrong_shape",
        )
        _need(
            actual.dtype == np.dtype("float32") and actual.attrs == array.attrs,
            "metadata_drift",
        )
        _need(
            np.array_equal(actual.row, array.row) and np.array_equal(actual.col, array.col),
            "grid_drift",
        )
        # Compare every block to the same immutable COG, including its mask.
        # Never materialize the entire result just to qualify a window.
        for y, x, h, w in windows:
            expected = _read_window(uri, seen, store, y, x, h, w)
            found = actual.isel(row=slice(y, y + h), col=slice(x, x + w)).compute().values
            _need(np.array_equal(found, expected, equal_nan=True), "pixel_or_mask_drift")
            valid += int(np.isfinite(found).sum())
    _need(valid > 0, "empty_result")
    # The canonical producer uses the clipped field (or thermal-field)
    # denominator, whereas the grid observed here includes the bounding box.
    # Report both; never equate unknown/different denominators.
    ratio = None
    if expected_valid_ratio is not None:
        ratio = float(expected_valid_ratio)
        _need(0.0 < ratio <= 1.0, "invalid_catalogue_valid_ratio")
    _need(
        store.version(uri) == seen and store.sha256(uri, seen) == source_sha,
        "source_bytes_changed",
    )
    _need(store.version(uri) == seen, "source_version_changed")
    manifest = {
        "schema": "sahool.eo.ready_cog_zarr_qualification/1",
        "scope": REMOTE_SCOPE if remote else SCOPE,
        **(
            {"source_transport": "disposable_s3", "source_object_version": list(seen)}
            if remote
            else {}
        ),
        "identity": identity,
        "source_cog_sha256": source_sha,
        "shape": [height, width],
        "crs_wkt": crs,
        "affine": affine,
        "units": units,
        "valid_pixels": valid,
        "nodata_pixels": height * width - valid,
        "observed_grid_valid_ratio": valid / (height * width),
        "catalogue_valid_pixel_ratio": ratio,
        "catalogue_ratio_denominator": "producer_field_clip_not_asserted",
        "dask_tasks": len(tasks),
        "chunk_files_sha256": _inventory(root / "data.zarr"),
    }
    (root / _MANIFEST).write_text(json.dumps(manifest, sort_keys=True, allow_nan=False) + "\n")
    digest = _file_hash(root / _MANIFEST)
    verify_bundle(root, digest)
    return digest, manifest, seen


async def qualify_ready_asset(
    *,
    db,
    store,
    tenant_id: str,
    field_id: str,
    indicator: str,
    date: str | None,
    fixture_root: Path,
    output: Path,
    remote_fixture_uri: str | None = None,
) -> dict[str, Any]:
    """Read the exact raster owner and confirm the row after Zarr qualification.

    The caller supplies the existing db_persist and object_store modules; this
    allows the existing isolated qualification fixture to own writes and setup.
    No tenant override, DB writes, cloud uploads, or production publication.
    """
    _need(str(uuid.UUID(tenant_id)) == tenant_id, "invalid_tenant")
    _need(bool(re.fullmatch(r"[A-Za-z0-9_-]{1,50}", field_id)), "invalid_field")
    _need(bool(re.fullmatch(r"[a-z0-9_]{1,32}", indicator)), "invalid_indicator")
    if date not in (None, "latest"):
        _need(str(iso_date.fromisoformat(date)) == date, "invalid_date")
    _need(not output.exists() and not output.is_symlink(), "output_exists")
    # A private isolated parent is part of the qualification contract. No
    # attacker or unrelated process may mutate these paths while we qualify.
    parent = output.parent.resolve(strict=True)
    _need(
        parent == output.parent.absolute()
        and parent.is_dir()
        and not (stat.S_IMODE(parent.stat().st_mode) & 0o077),
        "unsafe_output_parent",
    )
    _need(await db.field_owner_tenant(field_id) == tenant_id, "field_owner_mismatch")
    layer = await db.fetch_latest_asset(
        field_id, indicator, date=date, tenant_id=tenant_id, required=True
    )
    _need(
        layer is not None and layer.get("asset_status") == "ready",
        "ready_asset_required",
    )
    version = layer.get("_catalogue_version")
    _need(
        isinstance(version, tuple) and len(version) == 2 and all(v is not None for v in version),
        "catalogue_version_required",
    )
    _need(
        layer.get("index") == indicator and layer.get("acquisition_date"),
        "catalogue_identity_mismatch",
    )
    _need(
        date in (None, "latest") or layer["acquisition_date"] == date,
        "catalogue_date_mismatch",
    )
    identity = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "indicator": indicator,
        "acquisition_date": layer["acquisition_date"],
        "asset_id": version[0],
        "row_version": version[1],
        "scene_id": layer.get("scene_id"),
        "geometry_revision": layer.get("geometry_revision"),
        "field_geometry_hash": layer.get("field_geometry_hash"),
        "algorithm_version": layer.get("algorithm_version"),
        "qa_mask_version": layer.get("qa_mask_version"),
    }
    selected = dict(layer, tenant_id=tenant_id, field_id=field_id, index=indicator)
    uri = _source_path(layer["cog_url"], fixture_root, store, remote_fixture_uri=remote_fixture_uri)
    # Temp bundle disappears on mismatch/error; readers never see a completed
    # qualification bundle for a row that changed during conversion.
    with tempfile.TemporaryDirectory(prefix=".eo-zarr-", dir=output.parent) as temporary:
        root = Path(temporary) / "bundle"
        root.mkdir(mode=0o700)
        digest, manifest, seen = await asyncio.to_thread(
            _materialize,
            uri,
            root,
            store,
            identity=identity,
            expected_valid_ratio=layer.get("valid_pixel_ratio"),
        )
        await db.confirm_asset_versions([(selected, date)])
        _need(await db.field_owner_tenant(field_id) == tenant_id, "field_owner_changed")
        _need(store.version(uri) == seen, "source_version_changed")
        verify_bundle(root, digest)
        # mkdir is exclusive; rename alone could replace an empty directory
        # created by another caller. Publish the anchored manifest LAST.
        output.mkdir(mode=0o700)
        try:
            (root / "data.zarr").rename(output / "data.zarr")
            (root / _MANIFEST).rename(output / _MANIFEST)
            verify_bundle(output, digest)
        except Exception:
            shutil.rmtree(output)
            raise
    return {
        "scope": manifest["scope"],
        **(
            {
                "source_transport": manifest["source_transport"],
                "source_object_version": manifest["source_object_version"],
            }
            if remote_fixture_uri is not None
            else {}
        ),
        "manifest_sha256": digest,
        "identity": identity,
        "valid_pixels": manifest["valid_pixels"],
        "nodata_pixels": manifest["nodata_pixels"],
        "observed_grid_valid_ratio": manifest["observed_grid_valid_ratio"],
        "catalogue_valid_pixel_ratio": manifest["catalogue_valid_pixel_ratio"],
        "dask_tasks": manifest["dask_tasks"],
    }
