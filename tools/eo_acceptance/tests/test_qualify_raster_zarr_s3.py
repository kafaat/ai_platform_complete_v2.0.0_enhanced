"""Opt-in synthetic S3 roundtrip through the canonical owners, not a runtime publisher.

Invoked inside the existing disposable MinIO GDAL runner; no standalone remote
endpoint, production dataset, scheduler, or database write is permitted.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts.ci.s3_minio_gdal_live_acceptance import (
    _health,
    _load,
    validate_test_target,
)
from tools.eo_acceptance import qualify_raster_zarr as bridge


def _fixture_context(env):
    # Existing lab owns credentials, address and image lifecycle. Don't accept
    # S3_ENDPOINT or bucket from a service environment.
    endpoint = f"http://127.0.0.1:{env.get('S3_TEST_HOST_PORT', '')}"
    validate_test_target(endpoint, env.get("SAHOOL_S3_ACCEPTANCE_DISPOSABLE") == "1")
    if not re.fullmatch(
        r"sahool-s3-acceptance-[0-9a-f]{8}", env.get("S3_TEST_PROJECT", "")
    ):
        raise ValueError("disposable_project_required")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", env.get("S3_TEST_IMAGE_ID", "")):
        raise ValueError("disposable_image_identity_required")
    if not env.get("S3_TEST_ROOT_USER") or not env.get("S3_TEST_ROOT_PASSWORD"):
        raise ValueError("disposable_credentials_required")
    return endpoint


def test_disposable_context_rejects_unsafe_or_unbound_lab():
    env = {
        "S3_TEST_HOST_PORT": "19000",
        "SAHOOL_S3_ACCEPTANCE_DISPOSABLE": "1",
        "S3_TEST_PROJECT": "sahool-s3-acceptance-1234abcd",
        "S3_TEST_IMAGE_ID": "sha256:" + "0" * 64,
        "S3_TEST_ROOT_USER": "synthetic",
        "S3_TEST_ROOT_PASSWORD": "synthetic",
        "S3_ENDPOINT": "https://example.invalid",
    }
    assert _fixture_context(env) == "http://127.0.0.1:19000"
    for key, value in {
        "SAHOOL_S3_ACCEPTANCE_DISPOSABLE": "0",
        "S3_TEST_HOST_PORT": "9000@external.invalid",
        "S3_TEST_PROJECT": "production",
        "S3_TEST_IMAGE_ID": "unpinned",
        "S3_TEST_ROOT_PASSWORD": "",
    }.items():
        with pytest.raises(ValueError):
            _fixture_context(dict(env, **{key: value}))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _remote_receipt(client, bucket, prefix, anchor):
    """Check ALL synthetic bundle objects; reject missing, extra, or changed bytes."""
    entries = {}
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix + "/"
    ):
        for item in page.get("Contents", []):
            key = item["Key"]
            name = key.removeprefix(prefix + "/")
            with closing(
                client.get_object(Bucket=bucket, Key=key, IfMatch=item["ETag"])["Body"]
            ) as body:
                data = body.read()
            entries[name] = (item["ETag"], _sha(data))
            if name == "manifest.json":
                if _sha(data) != anchor:
                    raise ValueError("remote_manifest_digest_mismatch")
                manifest = json.loads(data)
    if "manifest.json" not in entries:
        raise ValueError("remote_manifest_missing")
    expected = {"manifest.json": anchor} | {
        "data.zarr/" + key: value
        for key, value in manifest["chunk_files_sha256"].items()
    }
    if {name: digest for name, (_, digest) in entries.items()} != expected:
        raise ValueError("remote_zarr_inventory_mismatch")
    return entries


@pytest.mark.parametrize(
    "mutation", ["missing", "extra", "chunk", "manifest", "absent_manifest"]
)
def test_remote_receipt_rejects_nonidentical_inventory(mutation):
    class FixtureClient:
        def __init__(self, values):
            self.values = values

        def get_paginator(self, operation):
            assert operation == "list_objects_v2"
            return self

        def paginate(self, *, Bucket, Prefix):
            assert Bucket == "synthetic" and Prefix == "bundle/"
            yield {
                "Contents": [
                    {"Key": k, "ETag": _sha(v)} for k, v in sorted(self.values.items())
                ]
            }

        def get_object(self, *, Bucket, Key, IfMatch):
            assert Bucket == "synthetic" and IfMatch == _sha(self.values[Key])
            return {"Body": io.BytesIO(self.values[Key])}

    contents = {"bundle/data.zarr/indicator/0.0": b"exact compressed synthetic bytes"}
    manifest = {
        "chunk_files_sha256": {"indicator/0.0": _sha(next(iter(contents.values())))}
    }
    contents["bundle/manifest.json"] = json.dumps(manifest).encode()
    anchor = _sha(contents["bundle/manifest.json"])
    assert (
        len(_remote_receipt(FixtureClient(contents), "synthetic", "bundle", anchor))
        == 2
    )
    if mutation == "missing":
        del contents["bundle/data.zarr/indicator/0.0"]
    elif mutation == "extra":
        contents["bundle/data.zarr/indicator/1.0"] = b"extra"
    elif mutation == "chunk":
        contents["bundle/data.zarr/indicator/0.0"] = b"altered"
    elif mutation == "manifest":
        contents["bundle/manifest.json"] = b"altered"
    else:
        del contents["bundle/manifest.json"]
    with pytest.raises(ValueError, match="remote_"):
        _remote_receipt(FixtureClient(contents), "synthetic", "bundle", anchor)


@pytest.mark.integration
def test_live_minio_cog_zarr_dask_roundtrip(tmp_path, monkeypatch):
    required = os.getenv("GEO_R14_S3_LIVE_REQUIRED") == "1"
    if not required:
        pytest.skip("must be invoked by the disposable MinIO runner")
    endpoint = _fixture_context(os.environ)  # must precede network/dependencies
    import dask
    import dask.array as da
    import numpy as np
    import s3fs
    import xarray as xr
    from dask.callbacks import Callback
    from rasterio.transform import from_origin

    directory = Path(__file__).resolve().parents[3] / "services/raster-service"
    monkeypatch.syspath_prepend(str(directory))
    import cog_writer

    # Load a fresh instance of each existing owner: no stale import-time flags.
    bucket = "geo-r14-" + uuid4().hex
    key = os.environ["S3_TEST_ROOT_USER"]
    secret = os.environ["S3_TEST_ROOT_PASSWORD"]
    for k, v in {
        "S3_ENDPOINT": endpoint,
        "S3_BUCKET": bucket,
        "S3_ACCESS_KEY": key,
        "S3_SECRET_KEY": secret,
        "S3_USE_SSL": "false",
        "S3_REGION": "us-east-1",
        "S3_ALLOW_PLAINTEXT_LOOPBACK": "true",
        "S3_ALLOW_PLAINTEXT_INTERNAL": "false",
        "S3_ALLOW_FILE_FALLBACK": "false",
        "AWS_EC2_METADATA_DISABLED": "true",
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
    }.items():
        monkeypatch.setenv(k, v)
    raster = _load("services/raster-service/object_store.py", "r14_lab_raster_store")
    blob = _load("shared/storage/blob_store.py", "r14_lab_blob_store")
    assert _health(endpoint) == 200
    client = blob._s3_client()
    assert client.meta.endpoint_url == endpoint
    client.create_bucket(Bucket=bucket)  # never attach to a pre-existing bucket

    # Qualify the actual canonical scalar COG locally using the previously
    # measured owner contract. DB is mocked in this lane; PG fixture is separate.
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "synthetic.tif"
    values = np.arange(70 * 73, dtype="float32").reshape(70, 73) / (70 * 73)
    values[:3, :] = np.nan
    values[18, 23:30] = np.nan
    result = cog_writer.write_cog(
        values,
        str(source),
        from_origin(400000, 1600000, 10, 10),
        crs="EPSG:32638",
        band_unit="unitless",
    )
    assert result["written"] and result["validation"]["valid"] is True
    tenant = str(uuid4())
    field = "fld_" + uuid4().hex

    async def owner(fid):
        assert fid == field
        return tenant

    async def fetch(fid, index, **kwargs):
        assert fid == field and index == "ndmi"
        assert kwargs == {"date": "2026-01-01", "tenant_id": tenant, "required": True}
        return {
            "index": index,
            "acquisition_date": "2026-01-01",
            "asset_status": "ready",
            "_catalogue_version": (1, "1"),
            "valid_pixel_ratio": 1.0,
            "cog_url": source.as_uri(),
        }

    async def confirm(reads):
        assert reads[0][0]["_catalogue_version"] == (1, "1")

    output = tmp_path / "bundle"
    proof = asyncio.run(
        bridge.qualify_ready_asset(
            db=SimpleNamespace(
                field_owner_tenant=owner,
                fetch_latest_asset=fetch,
                confirm_asset_versions=confirm,
            ),
            store=raster,
            tenant_id=tenant,
            field_id=field,
            indicator="ndmi",
            date="2026-01-01",
            fixture_root=source_dir,
            output=output,
        )
    )
    anchor = proof["manifest_sha256"]
    manifest = bridge.verify_bundle(output, anchor)

    # Canonical COG upload and per-window ETag-pinned owner reads on real MinIO.
    ref = raster.upload_cog(str(source), "synthetic/indicator.tif")
    assert ref == f"s3://{bucket}/synthetic/indicator.tif"
    version = raster.version(ref)
    assert raster.sha256(ref, version) == manifest["source_cog_sha256"]

    # Generic object writes stay in the single shared blob owner. This is a
    # unique lab prefix, not an atomic production multi-key publication API.
    prefix = "synthetic/qualified"
    assert not client.list_objects_v2(Bucket=bucket, Prefix=prefix + "/").get(
        "Contents"
    )
    paths = [p for p in sorted((output / "data.zarr").rglob("*")) if p.is_file()]
    for path in paths + [output / "manifest.json"]:  # manifest last
        name = prefix + "/" + path.relative_to(output).as_posix()
        assert blob.upload_bytes(
            name, path.read_bytes(), "application/octet-stream"
        ) == (f"s3://{bucket}/{name}")
    before = _remote_receipt(client, bucket, prefix, anchor)

    # Direct S3-backed, lazy Zarr reads using the standard Xarray/FsspecStore
    # path, not a downloaded array. All windows compare against the owner's
    # remote COG. S3FS here is scoped to the synthetic read only.
    assert s3fs.__version__
    tasks = []
    with (
        dask.config.set(scheduler="threads", num_workers=4),
        xr.open_zarr(
            f"s3://{bucket}/{prefix}/data.zarr",
            consolidated=True,
            chunks={},
            storage_options={
                "key": key,
                "secret": secret,
                "use_ssl": False,
                "client_kwargs": {"endpoint_url": endpoint, "region_name": "us-east-1"},
                "config_kwargs": {"s3": {"addressing_style": "path"}},
            },
        ) as ds,
    ):
        assert isinstance(ds.indicator.data, da.Array)
        assert ds.indicator.shape == values.shape
        assert ds.indicator.attrs["affine"] == manifest["affine"]
        assert ds.indicator.attrs["crs_wkt"] == manifest["crs_wkt"]
        assert ds.indicator.attrs["units"] == "unitless"
        with Callback(pretask=lambda task, *_: tasks.append(task)):
            for y in range(0, 70, 64):
                for x in range(0, 73, 64):
                    h, w = min(64, 70 - y), min(64, 73 - x)
                    remote = (
                        ds.indicator.isel(row=slice(y, y + h), col=slice(x, x + w))
                        .compute()
                        .values
                    )
                    expected = bridge._read_window(ref, version, raster, y, x, h, w)
                    assert np.array_equal(remote, expected, equal_nan=True)
    assert tasks and raster.version(ref) == version
    assert _remote_receipt(client, bucket, prefix, anchor) == before

    # Corrupt only a fresh synthetic Zarr chunk: a verified reader must refuse.
    chunk = next(
        name for name in before if re.fullmatch(r"data.zarr/indicator/\d+\.\d+", name)
    )
    assert blob.upload_bytes(
        prefix + "/" + chunk, b"changed synthetic chunk", "application/octet-stream"
    )
    with pytest.raises(ValueError, match="remote_zarr_inventory_mismatch"):
        _remote_receipt(client, bucket, prefix, anchor)
    # No credentials, URLs or customer data in evidence.
    report = {
        "result": "PASS_SCOPED",
        "scope": "synthetic loopback MinIO COG and direct Zarr read",
        "catalogue_owner": "mocked in this lane; restricted PG16 local bridge already separate",
        "source_cog_sha256": manifest["source_cog_sha256"],
        "local_manifest_sha256": anchor,
        "zarr_object_count": len(before),
        "dask_executed_tasks": len(tasks),
        "source_etag_checked": True,
        "tampered_chunk_rejected": True,
        "production_activation": False,
        "atomic_multi_object_publication": False,
    }
    if os.getenv("GEO_R14_S3_REPORT"):
        Path(os.environ["GEO_R14_S3_REPORT"]).write_text(
            json.dumps(report, indent=2) + "\n"
        )
    print(json.dumps(report, sort_keys=True))
