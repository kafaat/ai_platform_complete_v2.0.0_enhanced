"""R16 isolated, local-file Dask distributed reading qualification (NOT production).

Requires actual dask[distributed] in a disposable lab, verified canonical bundle,
and a loopback scheduler. No network endpoints other than loopback, no store writes.
"""
from __future__ import annotations

import argparse
from hashlib import sha1, sha256
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import time


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def file_sha(path):
    h = sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1048576), b""):
            h.update(block)
    return h.hexdigest()


def git_blob(path):
    b = path.read_bytes()
    return sha1(b"blob " + str(len(b)).encode() + b"\0" + b).hexdigest()


def summarize(records):
    values = sorted(r["seconds"] for r in records)
    return {"n": len(values), "p50_seconds": values[math.ceil(.5*len(values))-1],
            "p95_seconds": values[math.ceil(.95*len(values))-1], "max_seconds": values[-1]}


def worker_pid():
    return os.getpid()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--qualifier", type=Path, required=True)
    p.add_argument("--qualifier-blob", required=True)
    p.add_argument("--cog", type=Path, required=True)
    p.add_argument("--bundle", type=Path, required=True)
    p.add_argument("--manifest-sha256", required=True)
    p.add_argument("--expected-cog-sha256", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--repeats", type=int, default=20)
    a = p.parse_args()
    require(a.repeats >= 20, "minimum 20 repeats")
    require(not a.output.exists(), "new receipt only")
    require(not a.output.resolve().is_relative_to(a.bundle.resolve()), "output outside bundle")
    require(not a.bundle.is_symlink() and not a.cog.is_symlink(), "symlink input")
    require(git_blob(a.qualifier) == a.qualifier_blob, "qualifier blob changed")
    spec = importlib.util.spec_from_file_location("canonical_qualifier", a.qualifier)
    q = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(q)
    manifest = q.verify_bundle(a.bundle, a.manifest_sha256)
    require(manifest["source_cog_sha256"] == a.expected_cog_sha256 == file_sha(a.cog),
            "source COG bytes mismatch")
    import numpy as np
    import rasterio
    import xarray as xr
    import zarr
    import dask
    import dask.array as da
    import distributed
    from distributed import LocalCluster, Client, get_task_stream
    from rasterio.windows import Window

    seed = 142301
    workloads = {}
    expected = {}
    with rasterio.open(a.cog) as src:
        h, w = src.shape
        require([h, w] == manifest["shape"] and min(h,w) > 48, "fixture shape")
        require(src.dtypes == ("float32",) and list(src.transform)[:6] == manifest["affine"]
                and src.crs.to_wkt() == manifest["crs_wkt"], "source grid metadata")
        for n in (1, 100):
            # Exact same deterministic row/column selection used by R15.
            coordinates = np.random.default_rng(seed).integers(0,min(h,w)-48,size=(n,2))
            workloads[n] = [Window(int(c), int(r), 48, 48) for r,c in coordinates]
            expected[n] = [np.ma.asarray(src.read(1,window=win,masked=True),
                                        dtype="float32").filled(np.nan) for win in workloads[n]]
    def open_bundle():
        return xr.open_zarr(a.bundle/"data.zarr",consolidated=True,chunks={})
    def selections(ds, n):
        arr = ds.indicator
        require(isinstance(arr.data, da.Array), "not lazy")
        return [arr.isel(row=slice(int(w.row_off),int(w.row_off+w.height)),
                        col=slice(int(w.col_off),int(w.col_off+w.width))).data
                for w in workloads[n]]
    def validate(ds, n, actual):
        arr=ds.indicator
        require(list(arr.shape)==manifest["shape"] and arr.dims==("row","col")
                and arr.dtype==np.dtype("float32"),"shape or precision")
        require(arr.attrs["crs_wkt"]==manifest["crs_wkt"] and
                list(arr.attrs["affine"])==manifest["affine"],"georeference")
        require(np.array_equal(arr.row.values,np.arange(h)) and
                np.array_equal(arr.col.values,np.arange(w)),"pixel grid")
        require(all(np.array_equal(x,y,equal_nan=True)
                    for x,y in zip(actual,expected[n],strict=True)), "value/mask mismatch")

    start_cluster = time.perf_counter()
    # Explicitly bind the interprocess scheduler to loopback and no dashboard.
    # Scheduler is disposable and cannot reuse externally running workers.
    with LocalCluster(n_workers=2,threads_per_worker=2,processes=True,
                      host="127.0.0.1",dashboard_address=None,
                      worker_dashboard_address=None) as cluster, Client(cluster) as client:
        client.wait_for_workers(2,timeout=60)
        startup_elapsed = time.perf_counter()-start_cluster
        pids = client.run(worker_pid)
        require(len(pids)==2 and len(set(pids.values()))==2
                and os.getpid() not in pids.values(), "two worker processes required")

        def execute(ds, n):
            tasks = selections(ds,n)
            with get_task_stream(client=client) as stream:
                futures = client.compute(tasks)
                try:
                    actual = client.gather(futures)
                finally:
                    for future in futures:
                        future.release()
            records = [{"worker":str(x["worker"]), "key":str(x["key"])}
                       for x in stream.data if x.get("worker") is not None]
            require(records, "no worker task execution")
            require({r["worker"] for r in records}.issubset(pids), "unexpected worker")
            return actual, records

        results={}
        lanes=[(mode,n) for mode in ("cold_reader","warm_handle") for n in (1,100)]
        random.Random(seed).shuffle(lanes)
        for mode,n in lanes:
            readings=[]
            if mode=="warm_handle":
                ds=open_bundle()
                try:
                    actual,_=execute(ds,n)
                    validate(ds,n,actual)
                    for _ in range(a.repeats):
                        start=time.perf_counter()
                        actual,records=execute(ds,n)
                        elapsed=time.perf_counter()-start
                        validate(ds,n,actual)
                        readings.append({"seconds":elapsed,"task_count":len(records),
                                         "worker_ids":sorted({r["worker"] for r in records}),
                                         "task_events":records})
                finally:
                    ds.close()
            else:
                for _ in range(a.repeats):
                    start=time.perf_counter()
                    with open_bundle() as ds:
                        actual,records=execute(ds,n)
                        elapsed=time.perf_counter()-start
                        validate(ds,n,actual)
                    readings.append({"seconds":elapsed,"task_count":len(records),
                                     "worker_ids":sorted({r["worker"] for r in records}),
                                     "task_events":records})
            active={worker for r in readings for worker in r["worker_ids"]}
            if n==100:
                require(active==set(pids), "100 window lane did not use both processes")
            results[f"{mode}:{n}"]={"timing":summarize(readings),
                                    "records":readings,"all_pixels_and_masks_equal":True}
        require(client.run(worker_pid)==pids,"worker restarted")
    require(q.verify_bundle(a.bundle,a.manifest_sha256)==manifest,"bundle changed")
    require(file_sha(a.cog)==a.expected_cog_sha256,"COG changed")
    receipt={"scope":"SYNTHETIC_LOCAL_FILES_DISTRIBUTED_2_PROCESSES_NOT_REMOTE_OR_API",
             "source_sha_claim":a.source_sha,"qualifier_blob":a.qualifier_blob,
             "manifest_sha256":a.manifest_sha256,"cog_sha256":a.expected_cog_sha256,
             "versions":{"numpy":np.__version__,"rasterio":rasterio.__version__,
                         "xarray":xr.__version__,"zarr":zarr.__version__,
                         "dask":dask.__version__,"distributed":distributed.__version__},
             "worker_pids":pids,"workers":2,"threads_per_worker":2,
             "cluster_startup_seconds":startup_elapsed,"repeats":a.repeats,
             "cache_definition":"fresh reader or primed reader; no OS cache flush; no persist",
             "timing_note":"distributed task stream monitoring and gathering included; shared local file",
             "workload":"48x48 windows 1/100 from one identical scene, NOT field API requests",
             "results":results,"integrity":"PASS","production_acceptance":"NOT_PROVEN"}
    a.output.write_text(json.dumps(receipt,indent=2,allow_nan=False)+"\n")


if __name__=="__main__":
    main()
