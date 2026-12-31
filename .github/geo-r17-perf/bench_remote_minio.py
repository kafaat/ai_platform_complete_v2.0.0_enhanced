"""Read-only matched COG versus remote Zarr/Dask benchmark for a disposable MinIO lab.

No production data or endpoint, DB or object-store writes, upload, deployment, or
cache flush. An existing lab owner provides the exact source and anchored bundle.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path


def need(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def check_target(bucket, cog_uri, prefix, env):
    # Same disposable lab identity checks as the existing MinIO runner. No
    # network call before all destination/configuration checks have succeeded.
    from tools.eo_acceptance.tests.test_qualify_raster_zarr_s3 import _fixture_context

    need(env.get("GEO_R17_REMOTE_PERF_REQUIRED") == "1", "explicit_lab_required")
    endpoint = _fixture_context(env)
    need(env.get("S3_ENDPOINT") == endpoint, "endpoint_mismatch")
    need(env.get("S3_BUCKET") == bucket, "bucket_mismatch")
    need(
        re.fullmatch(r"geo-r(?:14|16|17)-[0-9a-f]{32}", bucket) is not None,
        "synthetic_bucket_required",
    )
    # Explicitly bound one-key synthetic namespace; no query, URL escapes or
    # externally supplied URL/host permitted.
    need(
        re.fullmatch(
            r"s3://" + re.escape(bucket) + r"/synthetic/[a-zA-Z0-9_-]+\.tif", cog_uri
        )
        is not None,
        "synthetic_cog_required",
    )
    need(
        re.fullmatch(r"synthetic/[a-zA-Z0-9_-]+", prefix) is not None,
        "synthetic_prefix_required",
    )
    need(
        env.get("S3_ALLOW_FILE_FALLBACK") == "false"
        and env.get("S3_ALLOW_PLAINTEXT_LOOPBACK") == "true"
        and env.get("S3_ALLOW_PLAINTEXT_INTERNAL") == "false",
        "explicit_loopback_no_fallback_required",
    )
    need(
        bool(env.get("S3_ACCESS_KEY")) and bool(env.get("S3_SECRET_KEY")),
        "lab_creds_required",
    )
    need(env.get("AWS_EC2_METADATA_DISABLED") == "true", "metadata_must_be_disabled")
    # No arbitrary proxy or web endpoint override. A lab launcher should
    # provide these settings before importing the canonical owner.
    for name in ("NO_PROXY", "no_proxy"):
        need(
            "127.0.0.1" in (env.get(name, "").split(",")), "loopback_no_proxy_required"
        )
    return endpoint


def source_blobs(source_sha):
    paths = [
        "services/raster-service/object_store.py",
        "shared/storage/blob_store.py",
        "tools/eo_acceptance/qualify_raster_zarr.py",
        "tools/eo_acceptance/tests/test_qualify_raster_zarr_s3.py",
        "scripts/ci/s3_minio_gdal_live_acceptance.py",
    ]
    got = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    need(got == source_sha, "source_checkout_mismatch")
    result = {}
    for path in paths:
        expect = subprocess.check_output(
            ["git", "rev-parse", f"HEAD:{path}"], text=True
        ).strip()
        own = subprocess.check_output(["git", "hash-object", path], text=True).strip()
        need(expect == own, "owner_blob_changed")
        result[path] = own
    return result


def summary(rows):
    times = sorted(r["seconds"] for r in rows)
    return {
        "n": len(times),
        "p50_seconds": times[math.ceil(0.5 * len(times)) - 1],
        "p95_seconds": times[math.ceil(0.95 * len(times)) - 1],
        "max_seconds": times[-1],
        "all_values_and_masks_equal": True,
    }


def measure(
    *,
    source_sha,
    bucket,
    cog_uri,
    prefix,
    bundle,
    anchor,
    expected_cog_sha256,
    repeats=20,
):
    """Return an in-memory receipt. Only read operations against MinIO."""
    need(re.fullmatch(r"[0-9a-f]{40}", source_sha), "pinned_source_sha_required")
    need(re.fullmatch(r"[0-9a-f]{64}", anchor), "manifest_sha256_required")
    need(re.fullmatch(r"[0-9a-f]{64}", expected_cog_sha256), "cog_sha256_required")
    need(repeats == 20, "exact_20_repetitions_required")
    endpoint = check_target(bucket, cog_uri, prefix, os.environ)
    blobs = source_blobs(source_sha)
    import dask
    import dask.array as da
    import numpy as np
    import rasterio
    import s3fs
    import xarray as xr
    import zarr
    from dask.callbacks import Callback
    from rasterio.windows import Window
    from scripts.ci.s3_minio_gdal_live_acceptance import _load
    from tools.eo_acceptance import qualify_raster_zarr as bridge
    from tools.eo_acceptance.tests.test_qualify_raster_zarr_s3 import _remote_receipt
    from zarr.core.sync import sync as zarr_sync
    from zarr.storage import FsspecStore

    raster = _load("services/raster-service/object_store.py", "r17_perf_raster_store")
    blob = _load("shared/storage/blob_store.py", "r17_perf_blob_store")
    need(raster._endpoint_url() == endpoint, "canonical_raster_endpoint_mismatch")
    need(raster.S3_BUCKET == bucket, "canonical_raster_bucket_mismatch")
    s3 = blob._s3_client()
    need(s3.meta.endpoint_url == endpoint, "canonical_blob_endpoint_mismatch")
    bundle = Path(bundle)
    manifest = bridge.verify_bundle(bundle, anchor)
    need(manifest["source_cog_sha256"] == expected_cog_sha256, "manifest_cog_mismatch")
    version = raster.version(cog_uri)
    need(
        raster.sha256(cog_uri, version) == expected_cog_sha256,
        "remote_cog_sha_mismatch",
    )
    before = _remote_receipt(s3, bucket, prefix, anchor)
    need(bool(before), "remote_bundle_missing")

    seed = 142301
    workloads = {}
    reference = {}

    def cog_grid(src):
        need(src.dtypes == ("float32",) and len(src.indexes) == 1, "cog_precision")
        need(list(src.shape) == manifest["shape"], "cog_shape")
        need(src.crs is not None and src.crs.to_wkt() == manifest["crs_wkt"], "cog_crs")
        need(list(src.transform)[:6] == manifest["affine"], "cog_transform")
        need(src.units[0] == manifest["units"], "cog_units")

    def read_cog(src, n):
        return [
            np.ma.asarray(src.read(1, window=win, masked=True), dtype="float32").filled(
                np.nan
            )
            for win in workloads[n]
        ]

    with raster.open_image(cog_uri) as src:
        cog_grid(src)
        h, w = src.shape
        need(min(h, w) > 48, "fixture_too_small")
        for n in (1, 100):
            # Same 48x48 window workload as R15, including deterministic order.
            coords = np.random.default_rng(seed).integers(
                0, min(h, w) - 48, size=(n, 2)
            )
            workloads[n] = [Window(int(c), int(r), 48, 48) for r, c in coords]
            reference[n] = read_cog(src, n)

    need(raster.version(cog_uri) == version, "reference_cog_changed")
    reference_counts = {
        str(n): {
            "finite": sum(int(np.count_nonzero(np.isfinite(v))) for v in reference[n]),
            "nodata": sum(int(np.count_nonzero(np.isnan(v))) for v in reference[n]),
        }
        for n in reference
    }

    def open_cog():
        return raster.open_image(cog_uri)

    @contextmanager
    def open_zarr():
        # Xarray's URI shortcut owns no explicit S3FS session close. Bind a
        # new async filesystem ourselves and create/close its client on Zarr's
        # own synchronous bridge loop (the same loop as async store reads).
        # Cold includes this open/close; warm uses exactly one primed handle.
        fs = s3fs.S3FileSystem(
            asynchronous=True,
            key=os.environ["S3_ACCESS_KEY"],
            secret=os.environ["S3_SECRET_KEY"],
            use_ssl=False,
            skip_instance_cache=True,
            client_kwargs={"endpoint_url": endpoint, "region_name": "us-east-1"},
            config_kwargs={"s3": {"addressing_style": "path"}},
        )
        client = zarr_sync(fs.set_session())
        try:
            store = FsspecStore(
                fs=fs, path=f"{bucket}/{prefix}/data.zarr", read_only=True
            )
            with xr.open_zarr(store, consolidated=True, chunks={}) as ds:
                yield ds
        except BaseException as operation_error:
            try:
                zarr_sync(client.close())
            except BaseException as close_error:  # noqa: BLE001 - group both errors, never suppress
                # A failed close must not hide a read, metadata or other
                # primary failure; fail the benchmark with BOTH errors.
                raise BaseExceptionGroup(
                    "remote_zarr_operation_and_close_failed",
                    [operation_error, close_error],
                ) from None
            raise
        else:
            zarr_sync(client.close())

    def zarr_grid(ds):
        arr = ds.indicator
        need(
            arr.dims == ("row", "col") and list(arr.shape) == manifest["shape"],
            "zarr_shape",
        )
        need(
            arr.dtype == np.dtype("float32") and isinstance(arr.data, da.Array),
            "zarr_precision",
        )
        need(arr.attrs["crs_wkt"] == manifest["crs_wkt"], "zarr_crs")
        need(list(arr.attrs["affine"]) == manifest["affine"], "zarr_transform")
        need(arr.attrs.get("units") == manifest["units"], "zarr_units")
        need(
            np.array_equal(arr.row.values, np.arange(h))
            and np.array_equal(arr.col.values, np.arange(w)),
            "zarr_pixel_grid",
        )

    def read_zarr(ds, n):
        arr = ds.indicator
        tasks = []
        selections = [
            arr.isel(
                row=slice(int(win.row_off), int(win.row_off + win.height)),
                col=slice(int(win.col_off), int(win.col_off + win.width)),
            ).data
            for win in workloads[n]
        ]
        with (
            dask.config.set(scheduler="threads", num_workers=4),
            Callback(pretask=lambda key, *_: tasks.append(key)),
        ):
            actual = dask.compute(*selections)
        need(bool(tasks), "no_dask_execution")
        return actual, len(tasks)

    def validate(actual, n):
        need(
            len(actual) == n
            and all(
                np.array_equal(found, expected, equal_nan=True)
                for found, expected in zip(actual, reference[n], strict=True)
            ),
            "value_or_mask_mismatch",
        )

    def execute(engine, handle, n):
        if engine == "cog":
            return read_cog(handle, n), None
        return read_zarr(handle, n)

    def metadata(engine, handle):
        if engine == "cog":
            cog_grid(handle)
        else:
            zarr_grid(handle)

    results = {}
    lanes = [
        (engine, mode, n)
        for engine in ("cog", "zarr_dask_threads4")
        for mode in ("cold_reader", "warm_handle")
        for n in (1, 100)
    ]
    random.Random(seed).shuffle(lanes)
    for engine, mode, n in lanes:
        opener = open_cog if engine == "cog" else open_zarr
        # Uniform timing boundary: open+read+close (cold); read only (warm).
        # Value and metadata checks occur outside the measurement boundary;
        # pinned COG version is checked before/after each lane.
        need(raster.version(cog_uri) == version, "cog_changed_before_lane")
        rows = []
        if mode == "cold_reader":
            for _ in range(repeats):
                start = time.perf_counter()
                with opener() as reader:
                    actual, tasks = execute(engine, reader, n)
                    # Close is part of a fresh reader's cost for both engines.
                elapsed = time.perf_counter() - start
                validate(actual, n)
                rows.append({"seconds": elapsed, "executed_dask_tasks": tasks})
            # Inspect metadata via separate new reader outside all timings.
            with opener() as reader:
                metadata(engine, reader)
        else:
            with opener() as reader:
                metadata(engine, reader)
                prime, _ = execute(engine, reader, n)
                validate(prime, n)
                for _ in range(repeats):
                    start = time.perf_counter()
                    actual, tasks = execute(engine, reader, n)
                    elapsed = time.perf_counter() - start
                    validate(actual, n)
                    rows.append({"seconds": elapsed, "executed_dask_tasks": tasks})
        need(raster.version(cog_uri) == version, "cog_changed_after_lane")
        results[f"{engine}:{mode}:{n}"] = {"summary": summary(rows), "rows": rows}

    need(_remote_receipt(s3, bucket, prefix, anchor) == before, "remote_bundle_changed")
    need(bridge.verify_bundle(bundle, anchor) == manifest, "local_anchor_changed")
    need(
        raster.version(cog_uri) == version
        and raster.sha256(cog_uri, version) == expected_cog_sha256,
        "remote_cog_changed",
    )
    improvement = {}
    for mode in ("cold_reader", "warm_handle"):
        for n in (1, 100):
            c = results[f"cog:{mode}:{n}"]["summary"]["p95_seconds"]
            z = results[f"zarr_dask_threads4:{mode}:{n}"]["summary"]["p95_seconds"]
            improvement[f"{mode}:{n}"] = (c - z) / c * 100
    return {
        "result": "PASS_SCOPED",
        "scope": "SYNTHETIC_LOOPBACK_MINIO_REMOTE_COG_VS_REMOTE_ZARR_DASK",
        "source_sha": source_sha,
        "owner_blobs": blobs,
        "manifest_sha256": anchor,
        "source_cog_sha256": expected_cog_sha256,
        "shape": manifest["shape"],
        "dask_threads": 4,
        "repetitions_per_lane": repeats,
        "workload": "1/100 48x48 windows from one synthetic scene; NOT field/API SLA",
        "cache_definition": "fresh reader or primed reader; no OS/server cache flush; no persist",
        "zarr_session_lifecycle": "explicit new async S3FS and read-only FsspecStore per reader; client closed on Zarr loop",
        "timing_definition": "cold open+read+close; warm read; equality outside timing",
        "reference_pixel_counts": reference_counts,
        "network_bytes": "NOT_MEASURED",
        "comparison_note": "COG reads sequential windows within one handle; Dask batches shared chunks and tasks",
        "catalogue_authority": "anchored source bytes; does not independently prove DB or atomic publisher",
        "storage_write_operations": 0,
        "versions": {
            "numpy": np.__version__,
            "rasterio": rasterio.__version__,
            "xarray": xr.__version__,
            "zarr": zarr.__version__,
            "dask": dask.__version__,
            "s3fs": s3fs.__version__,
        },
        "integrity": "all remote object hashes verified pre/post, COG digest and ETag checked",
        "results": results,
        "zarr_dask_p95_improvement_pct": improvement,
        "production_acceptance": "NOT_PROVEN",
    }


def write_receipt(receipt, output, bundle):
    output = Path(output)
    bundle = Path(bundle)
    need(not output.exists() and not output.is_symlink(), "new_receipt_required")
    need(
        not output.resolve().is_relative_to(bundle.resolve()), "receipt_outside_bundle"
    )
    parent = output.parent.resolve(strict=True)
    need(parent == output.parent.absolute() and parent.is_dir(), "safe_receipt_parent")
    need(not stat.S_IMODE(parent.stat().st_mode) & 0o077, "private_receipt_parent")
    with output.open("x", encoding="utf-8") as f:
        f.write(json.dumps(receipt, indent=2, allow_nan=False) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--bucket", required=True)
    p.add_argument("--cog-uri", required=True)
    p.add_argument("--prefix", required=True)
    p.add_argument("--bundle", type=Path, required=True)
    p.add_argument("--manifest-sha256", required=True)
    p.add_argument("--expected-cog-sha256", required=True)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    need(not a.output.exists() and not a.output.is_symlink(), "new_receipt_required")
    receipt = measure(
        source_sha=a.source_sha,
        bucket=a.bucket,
        cog_uri=a.cog_uri,
        prefix=a.prefix,
        bundle=a.bundle,
        anchor=a.manifest_sha256,
        expected_cog_sha256=a.expected_cog_sha256,
    )
    write_receipt(receipt, a.output, a.bundle)


if __name__ == "__main__":
    main()
