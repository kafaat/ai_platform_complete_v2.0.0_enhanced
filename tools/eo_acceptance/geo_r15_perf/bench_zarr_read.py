"""Read-only local Zarr benchmark for an independently verified canonical COG bundle.

No creation, writes to store, remote URL, or API claims. Delegate bundle verification to
the canonical qualifier. Use the same deterministic COG windows as the COG benchmark.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import importlib.util
import json
import math
from pathlib import Path
import platform
import random
import sys
import time


def digest(path):
    acc = sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            acc.update(block)
    return acc.hexdigest()


def git_blob(path):
    from hashlib import sha1
    data = path.read_bytes()
    return sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def check(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def summary(rows):
    times = sorted(row["seconds"] for row in rows)
    return {"n": len(times), "p50_seconds": times[math.ceil(len(times) * .5) - 1],
            "p95_seconds": times[math.ceil(len(times) * .95) - 1],
            "max_seconds": times[-1]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--qualifier", type=Path, required=True)
    p.add_argument("--qualifier-blob", required=True)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--bundle", type=Path, required=True)
    p.add_argument("--manifest-sha256", required=True)
    p.add_argument("--cog", type=Path, required=True)
    p.add_argument("--repeats", type=int, default=20)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    check(args.repeats >= 20, "need at least 20 repetitions")
    check(git_blob(args.qualifier) == args.qualifier_blob, "qualifier source blob mismatch")
    check(not args.bundle.is_symlink() and not args.cog.is_symlink(), "no symlinks")
    check(not args.output.exists(), "new output only")
    check(not args.output.resolve().is_relative_to(args.bundle.resolve()), "output outside bundle")
    spec = importlib.util.spec_from_file_location("canonical_qualifier", args.qualifier)
    qualifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qualifier)
    manifest = qualifier.verify_bundle(args.bundle, args.manifest_sha256)
    check(digest(args.cog) == manifest["source_cog_sha256"], "COG hash mismatch")
    import numpy as np
    import rasterio
    import xarray as xr
    import zarr
    import dask
    import dask.array as da
    from dask.callbacks import Callback
    from rasterio.windows import Window

    with rasterio.open(args.cog) as src:
        h, w = src.shape
        check(list(src.shape) == manifest["shape"], "source shape")
        check(src.dtypes == ("float32",), "source precision")
        check(list(src.transform)[:6] == manifest["affine"], "source transform")
        check(src.crs.to_wkt() == manifest["crs_wkt"], "source CRS")
        # NumPy RNG coordinates must stay within canonical COG grid.
        from bench_cog_read import sample_windows, SEED
        sizes = [1, 100] if min(h,w) > 48 else []
        check(bool(sizes), "fixture too small for 48x48 workload")
        # Reuse exactly the COG script's window positions when shape matches.
        workloads = {n: sample_windows(np.random.default_rng(SEED), min(h, w), n)
                     for n in sizes}
        expected = {}
        for n, windows in workloads.items():
            expected[n] = [np.ma.asarray(src.read(1, window=window, masked=True),
                             dtype="float32").filled(np.nan) for window in windows]
    def open_store(lazy):
        return xr.open_zarr(args.bundle / "data.zarr", consolidated=True,
                            chunks={} if lazy else None)
    def read_all(ds, windows, lazy):
        arr = ds.indicator
        slices = [arr.isel(row=slice(int(win.row_off), int(win.row_off+win.height)),
                           col=slice(int(win.col_off), int(win.col_off+win.width)))
                  for win in windows]
        seen = []
        if lazy:
            check(isinstance(arr.data, da.Array), "expected lazy Dask array")
            with dask.config.set(scheduler="threads", num_workers=4), Callback(
                    pretask=lambda key, *_: seen.append(key)):
                values = dask.compute(*(item.data for item in slices))
        else:
            values = tuple(item.values for item in slices)
        return values, len(seen)
    def check_results(ds, n, actual):
        arr = ds.indicator
        check(list(arr.shape) == manifest["shape"] and arr.dims == ("row", "col")
              and arr.dtype == np.dtype("float32"), "result shape/dims/dtype")
        check(arr.attrs["crs_wkt"] == manifest["crs_wkt"] and
              list(arr.attrs["affine"]) == manifest["affine"], "result georeference")
        check(np.array_equal(arr.row.values, np.arange(h)) and
              np.array_equal(arr.col.values, np.arange(w)), "result pixel index")
        check(all(np.array_equal(a, b, equal_nan=True) for a, b in zip(actual, expected[n],
              strict=True)), "pixels/masks mismatch")
    results = {}
    order = [(lazy, mode, n) for lazy in (False, True)
             for mode in ("cold_reader", "warm_handle") for n in sizes]
    random.Random(142301).shuffle(order)
    for lazy, mode, n in order:
        lane = f"{'dask_threads4' if lazy else 'xarray_direct'}:{mode}:{n}"
        samples = []
        windows = workloads[n]
        if mode == "warm_handle":
            ds = open_store(lazy)
            try:
                actual, _ = read_all(ds, windows, lazy)
                check_results(ds, n, actual)
                for _ in range(args.repeats):
                    start = time.perf_counter()
                    actual, tasks = read_all(ds, windows, lazy)
                    seconds = time.perf_counter() - start
                    check_results(ds, n, actual)
                    check(not lazy or tasks > 0, "no Dask tasks executed")
                    samples.append({"seconds": seconds, "dask_tasks": tasks})
            finally:
                ds.close()
        else:
            for _ in range(args.repeats):
                start = time.perf_counter()
                with open_store(lazy) as ds:
                    actual, tasks = read_all(ds, windows, lazy)
                    seconds = time.perf_counter() - start
                    check_results(ds, n, actual)
                check(not lazy or tasks > 0, "no Dask tasks executed")
                samples.append({"seconds": seconds, "dask_tasks": tasks})
        results[lane] = {"timing": summary(samples), "records": samples,
                         "all_pixels_and_masks_equal": True}
    check(qualifier.verify_bundle(args.bundle, args.manifest_sha256) == manifest,
          "bundle changed")
    check(digest(args.cog) == manifest["source_cog_sha256"], "COG changed")
    receipt = {"scope": "LOCAL_ZARR_SYNTHETIC_READ_NOT_REMOTE_OR_API",
               "source_sha_claim": args.source_sha, "qualifier_blob": args.qualifier_blob,
               "manifest_sha256": args.manifest_sha256, "cog_sha256": manifest["source_cog_sha256"],
               "shape": manifest["shape"], "repeats": args.repeats,
               "versions": {"python": platform.python_version(), "numpy": np.__version__,
                            "rasterio": rasterio.__version__, "xarray": xr.__version__,
                            "zarr": zarr.__version__, "dask": dask.__version__},
               "cold_definition": "fresh xarray handle (metadata included); no cache flush",
               "warm_definition": "same opened dataset after prime; no persist of Dask results",
               "workload": "same immutable scene, 48x48 windows, 1 or 100; not API fields",
               "samples": results, "integrity": "PASS", "production_acceptance": "NOT_PROVEN"}
    args.output.write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
