"""Qualification-only COG reads on deterministic scratch data and loopback HTTP.

No production inputs, credentials, storage service configuration or external URL.
Cold means a new reader and, for HTTP, a new object URL alias. OS cache is not
flushed. HTTP server reads the same immutable local file; this is not MinIO/S3.
"""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import platform
import re
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
import time

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

SEED = 142301


def digest(data):
    return sha256(data).hexdigest()


def summary(samples):
    assert len(samples) >= 20
    a = sorted(s["seconds"] for s in samples)

    def p(percentile):
        return a[math.ceil(len(a) * percentile) - 1]

    return {"n": len(a), "p50_seconds": p(.50), "p95_seconds": p(.95), "max_seconds": a[-1]}


class Counters:
    def __init__(self):
        self.lock = Lock()
        self.values = Counter()

    def add(self, **kw):
        with self.lock:
            self.values.update(kw)

    def snapshot(self):
        with self.lock:
            return self.values.copy()


def loopback(path, counter):
    size = path.stat().st_size
    etag = '"' + digest(path.read_bytes()) + '"'

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *unused):
            pass

        def do_HEAD(self):
            self.serve(False)

        def do_GET(self):
            self.serve(True)

        def serve(self, body):
            # No arbitrary paths or external redirects.
            if not re.fullmatch(r"/[\w-]+/cog\.tif", self.path):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                counter.add(other=1)
                return
            start, stop = 0, size - 1
            rg = self.headers.get("Range")
            if rg:
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", rg)
                if not match or int(match[1]) >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    counter.add(invalid_range=1)
                    return
                start = int(match[1])
                stop = min(size - 1, int(match[2])) if match[2] else size - 1
                if stop < start:
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    counter.add(invalid_range=1)
                    return
            length = stop - start + 1
            self.send_response(206 if rg else 200)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Content-Type", "image/tiff")
            if rg:
                self.send_header("Content-Range", f"bytes {start}-{stop}/{size}")
            self.end_headers()
            if not body:
                counter.add(head=1)
                return
            with path.open("rb") as fp:
                fp.seek(start)
                remaining = length
                while remaining:
                    data = fp.read(min(65536, remaining))
                    if not data:
                        raise RuntimeError("fixture shortened")
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError):
                        counter.add(interrupted_response=1)
                        return
                    counter.add(payload_bytes=len(data))
                    remaining -= len(data)
            counter.add(range_get=1 if rg else 0, whole_get=0 if rg else 1)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def sample_windows(rng, size, number):
    return [Window(int(col), int(row), 48, 48)
            for row, col in rng.integers(0, size - 48, size=(number, 2))]


def normalize(vals):
    return np.ma.asarray(vals, dtype=np.float32).filled(np.nan)


def read(reader, windows):
    return [normalize(reader.read(1, masked=True, window=w)) for w in windows]


def verify(arrays, fixture, windows):
    assert len(arrays) == len(windows)
    for a, w in zip(arrays, windows):
        row, col = int(w.row_off), int(w.col_off)
        expect = fixture[row:row + int(w.height), col:col + int(w.width)]
        if a.dtype != expect.dtype or not np.array_equal(a, expect, equal_nan=True):
            raise ValueError("fixture pixel or NoData mismatch")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-tree", required=True, type=Path, help="verified checkout or isolated source tree with canonical cog_writer")
    parser.add_argument("--sha", required=True, help="qualified source context (binding checked separately by caller)")
    parser.add_argument("--writer-blob", required=True, help="expected Git blob SHA1 of canonical writer")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--size", type=int, default=1536)
    parser.add_argument("--existing-cog", type=Path, help="read only the same verified fixture as Zarr")
    args = parser.parse_args()
    assert args.repeats >= 20 and 1024 <= args.size <= 1999
    assert re.fullmatch(r"[0-9a-f]{40}", args.sha)
    assert not args.output.exists(), "evidence output must be new"
    srcdir = args.source_tree.resolve() / "services/raster-service"
    writer_path = srcdir / "cog_writer.py"
    writer = writer_path.read_bytes()
    from hashlib import sha1
    blob = sha1(b"blob " + str(len(writer)).encode() + b"\0" + writer).hexdigest()
    assert blob == args.writer_blob, (blob, args.writer_blob)
    sys.path.insert(0, str(srcdir))
    import cog_writer
    rng = np.random.default_rng(SEED)
    arr = rng.uniform(-1.0, 1.0, (args.size, args.size)).astype("float32")
    arr[::11, 2::7] = np.nan
    arr[0:48, 0:48] = np.nan
    jobs = {str(n): sample_windows(np.random.default_rng(SEED), args.size, n) for n in (1, 100)}
    result = {
        "scope": "SYNTHETIC_COG_LOOPBACK_READ_ONLY_NOT_SERVICE_OR_S3_ACCEPTANCE",
        "source_context": args.sha,
        "writer_blob": blob,
        "writer_sha256": digest(writer),
        "python": platform.python_version(),
        "rasterio": rasterio.__version__,
        "gdal": rasterio.__gdal_version__,
        "numpy": np.__version__,
        "platform": platform.platform(),
        "seed": SEED, "shape": list(arr.shape),
        "valid": int(np.isfinite(arr).sum()),
        "nodata": int(np.isnan(arr).sum()),
        "cold_definition": "new reader; new URI alias for HTTP; OS/GDAL global cache not explicitly flushed",
        "warm_definition": "same live handle after same-window priming; verification outside timer",
        "http_definition": "loopback read-only Range responder for fixture file; no remote MinIO/AWS",
        "workload_definition": "1 or 100 windows in one synthetic scene; not real fields or API requests",
        "logical_array_bytes": int(arr.nbytes),
        "window_shape": [48, 48],
        "repeats": args.repeats,
        "samples": {},
        "acceptance": {"correctness_required": True, "performance_decision": "NO_PRODUCTION_CLAIM"},
    }
    with TemporaryDirectory(prefix="r14-cog-bench-") as tmp:
        if args.existing_cog:
            assert not args.existing_cog.is_symlink() and args.existing_cog.is_file()
            fixture = args.existing_cog.resolve(strict=True)
            assert cog_writer.validate_cog(str(fixture))["valid"] is True
            with rasterio.open(fixture) as source:
                assert source.shape == arr.shape
                assert np.array_equal(normalize(source.read(1, masked=True)), arr, equal_nan=True)
        else:
            fixture = Path(tmp) / "cog.tif"
            wrote = cog_writer.write_cog(arr, str(fixture), from_origin(400000, 1600000, 10, 10), crs="EPSG:32638")
            assert wrote["written"] and wrote["validation"]["valid"], wrote
        result["fixture_sha256"] = digest(fixture.read_bytes())
        result["fixture_bytes"] = fixture.stat().st_size
        counters = Counters()
        server, thread = loopback(fixture, counters)
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", VSI_CACHE=False, GDAL_HTTP_MAX_RETRY=0):
                for n, windows in jobs.items():
                    for backend in ("local", "http"):
                        for mode in ("cold_reader", "warm_handle"):
                            key = f"{backend}:{mode}:{n}"
                            samples = []
                            warm_source = str(fixture) if backend == "local" else f"/vsicurl/{base}/warm-{n}/cog.tif"
                            # Warm samples are separate from cold measurements; keep the same handle.
                            if mode == "warm_handle":
                                with rasterio.open(warm_source) as src:
                                    verify(read(src, windows), arr, windows)
                                    for idx in range(args.repeats):
                                        before = counters.snapshot()
                                        start = time.perf_counter()
                                        arrays = read(src, windows)
                                        elapsed = time.perf_counter() - start
                                        diff = counters.snapshot() - before
                                        verify(arrays, arr, windows)
                                        samples.append({"seconds": elapsed, "http_counts": dict(diff) if backend == "http" else None})
                            else:
                                for idx in range(args.repeats):
                                    source = str(fixture) if backend == "local" else f"/vsicurl/{base}/cold-{n}-{idx}/cog.tif"
                                    before = counters.snapshot()
                                    start = time.perf_counter()
                                    with rasterio.open(source) as src:
                                        arrays = read(src, windows)
                                    elapsed = time.perf_counter() - start
                                    diff = counters.snapshot() - before
                                    verify(arrays, arr, windows)
                                    samples.append({"seconds": elapsed, "http_counts": dict(diff) if backend == "http" else None})
                            aggregate = Counter()
                            if backend == "http":
                                for sample in samples:
                                    aggregate.update(sample["http_counts"])
                                assert not aggregate["invalid_range"] and not aggregate["interrupted_response"], aggregate
                                # A URI not previously seen must contact the range server.
                                if mode == "cold_reader":
                                    assert aggregate["range_get"] >= args.repeats
                            result["samples"][key] = {"timing": summary(samples), "http_totals": dict(aggregate) if backend == "http" else None, "all_pixels_and_masks_equal": True, "records": samples}
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        assert digest(fixture.read_bytes()) == result["fixture_sha256"]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as out:
        json.dump(result, out, indent=2, allow_nan=False)
        out.write("\n")
    print(json.dumps({k: {**v["timing"], "http_totals": v["http_totals"]} for k, v in result["samples"].items()}, indent=2))


if __name__ == "__main__":
    main()
