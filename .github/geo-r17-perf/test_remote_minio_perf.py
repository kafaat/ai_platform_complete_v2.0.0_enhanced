"""Optional same-fixture adapter; source R16's existing disposable writer remains sole writer.

This is qualification-only. It adds a read-only performance observation to the
existing real restricted PG/MinIO witness before that fixture's tamper exercise.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from bench_remote_minio import digest, measure, write_receipt
from tools.eo_acceptance import qualify_raster_zarr as bridge
from tools.eo_acceptance.tests.test_qualify_raster_zarr_pg_s3 import (
    _restricted_catalogue,
)
from tools.eo_acceptance.tests.test_qualify_raster_zarr_s3 import _run_minio_roundtrip


@pytest.mark.integration
def test_remote_minio_performance_same_existing_fixture(tmp_path, monkeypatch):
    # Fail closed: lab opt-in and exact restricted role setup are handled by
    # the existing fixture; no new setup scripts or mocked owner read path.
    if os.getenv("GEO_R17_REMOTE_PERF_REQUIRED") != "1":
        pytest.fail("must be invoked inside the disposable performance lane")
    receipt_file = Path(os.environ["GEO_R17_REMOTE_PERF_REPORT"])
    source_sha = os.environ["GEO_R17_SOURCE_SHA"]
    observations = []

    @contextmanager
    def observed_catalogue(source, values, patch):
        with _restricted_catalogue(source, values, patch) as catalogue:
            original = catalogue.verify
            calls = 0

            def verify_then_measure(identity):
                nonlocal calls
                original(identity)  # always preserve original owner verification
                calls += 1
                # R16 existing fixture sequence: first local proof, second
                # stable remote COG+Zarr proof, third tamper recovery. Observe
                # only the second, prior to any corruption exercise.
                if calls == 2:
                    bundle = tmp_path / "bundle"
                    anchor = digest(bundle / "manifest.json")
                    manifest = bridge.verify_bundle(bundle, anchor)
                    assert manifest["identity"] == identity
                    bucket = os.environ["S3_BUCKET"]
                    receipt = measure(
                        source_sha=source_sha,
                        bucket=bucket,
                        cog_uri=f"s3://{bucket}/synthetic/indicator.tif",
                        prefix="synthetic/qualified",
                        bundle=bundle,
                        anchor=anchor,
                        expected_cog_sha256=manifest["source_cog_sha256"],
                    )
                    receipt["fixture_scope"] = (
                        "same restricted PG16/PostGIS READY local COG row, exact remote COG mirror "
                        "and anchored Zarr; not a direct S3 READY row or production API"
                    )
                    original(identity)  # confirm same row after benchmark
                    observations.append((receipt, bundle))

            catalogue.verify = verify_then_measure
            yield catalogue

    _run_minio_roundtrip(tmp_path, monkeypatch, observed_catalogue)
    # Emit success only after the original live fixture finishes all its
    # stale/tamper/recovery assertions and cleanup without exception.
    assert len(observations) == 1
    receipt, bundle = observations[0]
    assert len(receipt["results"]) == 8
    assert sum(lane["summary"]["n"] for lane in receipt["results"].values()) == 160
    write_receipt(receipt, receipt_file, bundle)
