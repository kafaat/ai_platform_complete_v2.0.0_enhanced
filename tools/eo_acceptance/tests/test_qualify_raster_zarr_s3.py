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
from contextlib import closing, contextmanager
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
    if not re.fullmatch(r"sahool-s3-acceptance-[0-9a-f]{8}", env.get("S3_TEST_PROJECT", "")):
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


@contextmanager
def _open_remote(bucket, prefix, endpoint, key, secret):
    import s3fs
    import xarray as xr
    from zarr.core.sync import sync
    from zarr.storage import FsspecStore

    fs = s3fs.S3FileSystem(
        asynchronous=True,
        key=key,
        secret=secret,
        use_ssl=False,
        skip_instance_cache=True,
        client_kwargs={"endpoint_url": endpoint, "region_name": "us-east-1"},
        config_kwargs={"s3": {"addressing_style": "path"}},
    )
    session = sync(fs.set_session())
    try:
        store = FsspecStore(fs=fs, path=f"{bucket}/{prefix}/data.zarr", read_only=True)
        with xr.open_zarr(store, consolidated=True, chunks={}) as ds:
            yield ds
    finally:
        sync(session.close())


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
        "data.zarr/" + key: value for key, value in manifest["chunk_files_sha256"].items()
    }
    if {name: digest for name, (_, digest) in entries.items()} != expected:
        raise ValueError("remote_zarr_inventory_mismatch")
    return entries


@pytest.mark.parametrize("mutation", ["missing", "extra", "chunk", "manifest", "absent_manifest"])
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
                "Contents": [{"Key": k, "ETag": _sha(v)} for k, v in sorted(self.values.items())]
            }

        def get_object(self, *, Bucket, Key, IfMatch):
            assert Bucket == "synthetic" and IfMatch == _sha(self.values[Key])
            return {"Body": io.BytesIO(self.values[Key])}

    contents = {"bundle/data.zarr/indicator/0.0": b"exact compressed synthetic bytes"}
    manifest = {"chunk_files_sha256": {"indicator/0.0": _sha(next(iter(contents.values())))}}
    contents["bundle/manifest.json"] = json.dumps(manifest).encode()
    anchor = _sha(contents["bundle/manifest.json"])
    assert len(_remote_receipt(FixtureClient(contents), "synthetic", "bundle", anchor)) == 2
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


@contextmanager
def _mock_catalogue(source, _values, _monkeypatch):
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

    yield SimpleNamespace(
        db=SimpleNamespace(
            field_owner_tenant=owner,
            fetch_latest_asset=fetch,
            confirm_asset_versions=confirm,
        ),
        tenant=tenant,
        field=field,
        foreign=None,
        verify=lambda _identity: None,
        revoke=lambda _args, _identity, _anchor: None,
        label="mocked in this lane; restricted PG16 local bridge already separate",
        report=dict,
    )


@pytest.mark.integration
def test_live_minio_cog_zarr_dask_roundtrip(tmp_path, monkeypatch):
    required = os.getenv("GEO_R14_S3_LIVE_REQUIRED") == "1"
    if not required:
        pytest.skip("must be invoked by the disposable MinIO runner")
    _run_minio_roundtrip(tmp_path, monkeypatch, _mock_catalogue)


def _run_minio_roundtrip(
    tmp_path, monkeypatch, catalogue_fixture, *, remote_ready=False, advisor_witness=None
):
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

    # The baseline still uses a local READY row. The explicit remote lane
    # creates the object first and inserts its actual URI into the READY row.
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "synthetic.tif"
    # More than one 512-wide tile removes GDAL's single-tile ambiguity in the
    # remote layout gate. Missing pixels represent a known synthetic mask only.
    shape = (70, 513) if remote_ready else (70, 73)
    values = np.arange(np.prod(shape), dtype="float32").reshape(shape) / np.prod(shape)
    values = values.astype("float32")
    qa_evidence = None
    if remote_ready:
        from raster_cloud_mask_strategies import Sentinel2SCLStrategy, qa_mask_version

        # Real strategy execution on a synthetic SCL band; not a real scene.
        scl = np.full(shape, 4, dtype="uint8")
        scl[:3, :] = 8
        scl[18, 23:30] = 0
        qa = Sentinel2SCLStrategy().apply(
            np=np,
            band_reader=lambda _index: scl,
            band_mapping=SimpleNamespace(scl=1),
            target_shape=shape,
            valid_mask=np.ones(shape, dtype=bool),
        )
        assert qa.cloud_mask_applied and qa.mask is not None
        values[qa.mask] = np.nan
        assert np.array_equal(np.isnan(values), np.isin(scl, [0, 8]))
        qa_evidence = {
            "mask": qa_mask_version(qa.strategy, sources=qa.sources),
            "cloud_pct": qa.cloud_pct,
            "valid_ratio": float(np.isfinite(values).sum() / values.size),
        }
        assert 0 < qa_evidence["cloud_pct"] < 100
    else:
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
    remote_uri = None
    if remote_ready:
        remote_uri = raster.upload_cog(str(source), "synthetic/indicator.tif")
        assert remote_uri == f"s3://{bucket}/synthetic/indicator.tif"
    fixture_args = {"remote_uri": remote_uri, "qa_evidence": qa_evidence} if remote_ready else {}
    with catalogue_fixture(source, values, monkeypatch, **fixture_args) as catalogue:
        # In the actual S3 lane there is deliberately no readable local COG
        # from now on: the exact READY URI, owner range reads and bytes win.
        if remote_ready:
            source.unlink()
            assert not source.exists()
        output = tmp_path / "bundle"
        args = {
            "db": catalogue.db,
            "store": raster,
            "tenant_id": catalogue.tenant,
            "field_id": catalogue.field,
            "indicator": catalogue.indicator if remote_ready else "ndmi",
            "date": catalogue.acquired if remote_ready else "2026-01-01",
            **({"remote_fixture_uri": remote_uri} if remote_ready else {}),
            "fixture_root": source_dir,
            "output": output,
        }
        if catalogue.foreign is not None:
            with pytest.raises(ValueError, match="field_owner_mismatch"):
                asyncio.run(bridge.qualify_ready_asset(**dict(args, tenant_id=catalogue.foreign)))
            assert not output.exists()
        proof = asyncio.run(bridge.qualify_ready_asset(**args))
        anchor = proof["manifest_sha256"]
        manifest = bridge.verify_bundle(output, anchor)
        assert manifest["identity"] == proof["identity"]
        catalogue.verify(proof["identity"])
        # In the old lane only, mirror local bytes; never mirror a remote row.
        ref = (
            remote_uri
            if remote_ready
            else raster.upload_cog(str(source), "synthetic/indicator.tif")
        )
        assert ref == f"s3://{bucket}/synthetic/indicator.tif"
        version = raster.version(ref)
        assert raster.sha256(ref, version) == manifest["source_cog_sha256"]
        if remote_ready:
            assert proof["scope"] == bridge.REMOTE_SCOPE
            assert proof["source_transport"] == "disposable_s3"
            assert (
                proof["source_object_version"] == manifest["source_object_version"] == list(version)
            )

        # Generic object writes stay in the single shared blob owner. This is a
        # unique lab prefix, not an atomic production multi-key publication API.
        prefix = "synthetic/" + anchor if remote_ready else "synthetic/qualified"
        assert not client.list_objects_v2(Bucket=bucket, Prefix=prefix + "/").get("Contents")
        paths = [p for p in sorted((output / "data.zarr").rglob("*")) if p.is_file()]
        for path in paths + [output / "manifest.json"]:  # manifest last
            name = prefix + "/" + path.relative_to(output).as_posix()
            assert blob.upload_bytes(name, path.read_bytes(), "application/octet-stream") == (
                f"s3://{bucket}/{name}"
            )
        before = _remote_receipt(client, bucket, prefix, anchor)

        # Direct S3-backed, lazy Zarr reads using the standard Xarray/FsspecStore
        # path, not a downloaded array. All windows compare against the owner's
        # remote COG. S3FS here is scoped to the synthetic read only.
        assert s3fs.__version__

        def read_remote():
            tasks = []
            with (
                dask.config.set(scheduler="threads", num_workers=4),
                _open_remote(bucket, prefix, endpoint, key, secret) as ds,
            ):
                assert isinstance(ds.indicator.data, da.Array)
                assert ds.indicator.shape == values.shape
                assert ds.indicator.attrs["affine"] == manifest["affine"]
                assert ds.indicator.attrs["crs_wkt"] == manifest["crs_wkt"]
                assert ds.indicator.attrs["units"] == "unitless"
                with Callback(pretask=lambda task, *_: tasks.append(task)):
                    height, width = values.shape
                    for y in range(0, height, 64):
                        for x in range(0, width, 64):
                            h, w = min(64, height - y), min(64, width - x)
                            remote = (
                                ds.indicator.isel(row=slice(y, y + h), col=slice(x, x + w))
                                .compute()
                                .values
                            )
                            expected = bridge._read_window(ref, version, raster, y, x, h, w)
                            assert np.array_equal(remote, expected, equal_nan=True)
            assert tasks and raster.version(ref) == version
            return len(tasks)

        if remote_ready:
            from botocore.exceptions import ClientError

            identity = proof["identity"]

            def verify_staged(candidate, digest):
                if candidate != identity or digest != anchor:
                    return False
                assert _remote_receipt(client, bucket, prefix, digest) == before
                catalogue.verify(candidate)
                return raster.version(ref) == version

            with pytest.raises(ClientError) as missing:
                raster.require_zarr_generation(client, identity, anchor)
            assert missing.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
            with pytest.raises(ValueError, match="unverified_zarr_generation"):
                raster.commit_zarr_generation(
                    client, identity, "0" * 64, verify_ready=verify_staged
                )
            # Repeat the same conditional commit to simulate a lost acknowledgement.
            for _ in range(2):
                marker = raster.commit_zarr_generation(
                    client, identity, anchor, verify_ready=verify_staged
                )
                assert raster.require_zarr_generation(client, identity, anchor) == marker
            # A competing writer cannot replace an existing generation.
            competing = tmp_path / "competing"
            competing.write_bytes(b"0" * 64)
            with pytest.raises(raster.ObjectStoreUploadError):
                raster._write_once(client, str(competing), marker)
            with pytest.raises(ValueError, match="zarr_commit_mismatch"):
                raster.require_zarr_generation(client, identity, "0" * 64)
            assert raster.require_zarr_generation(client, identity, anchor) == marker
            assert raster.zarr_commit_key(dict(identity, tenant_id=catalogue.foreign)) != marker
            assert raster.zarr_commit_key(dict(identity, row_version="other")) != marker
        tasks_count = read_remote()
        assert _remote_receipt(client, bucket, prefix, anchor) == before
        catalogue.verify(proof["identity"])
        # Corrupt only a fresh synthetic Zarr chunk: a verified reader must refuse.
        chunk = next(name for name in before if re.fullmatch(r"data.zarr/indicator/\d+\.\d+", name))
        assert blob.upload_bytes(
            prefix + "/" + chunk, b"changed synthetic chunk", "application/octet-stream"
        )
        with pytest.raises(ValueError, match="remote_zarr_inventory_mismatch"):
            _remote_receipt(client, bucket, prefix, anchor)
        # A fresh synthetic generation may be recovered from its intact local
        # receipt. This is a lab-only repair of bytes, not a production publisher.
        assert (
            blob.upload_bytes(
                prefix + "/" + chunk,
                (output / chunk).read_bytes(),
                "application/octet-stream",
            )
            == f"s3://{bucket}/{prefix}/{chunk}"
        )
        recovered = _remote_receipt(client, bucket, prefix, anchor)
        assert {k: v[1] for k, v in recovered.items()} == {k: v[1] for k, v in before.items()}
        recovery_tasks = read_remote()
        assert _remote_receipt(client, bucket, prefix, anchor) == recovered
        catalogue.verify(proof["identity"])
        source_version_rejected = False

        def exercise_faults(consume):
            nonlocal source_version_rejected
            faults = {}

            def on_stale():
                faults["stale"] = consume("stale")

            if consume is None:
                catalogue.revoke(args, proof["identity"], anchor)
            else:
                catalogue.revoke(args, proof["identity"], anchor, on_stale)
            source_version_rejected = False
            if remote_ready:
                # Independently invalidate the actual READY source object's ETag
                # in this disposable bucket. Old generation reads must refuse even
                # though the restored catalogue row is READY again. Restore original
                # bytes by conditional retrieval from the owner store, not local COG.
                object_key = "synthetic/indicator.tif"
                with closing(
                    client.get_object(Bucket=bucket, Key=object_key, IfMatch=version[1])["Body"]
                ) as stream:
                    original = stream.read()
                assert _sha(original) == manifest["source_cog_sha256"]
                try:
                    assert (
                        blob.upload_bytes(object_key, b"synthetic changed COG", "image/tiff") == ref
                    )
                    assert raster.version(ref) != version
                    with pytest.raises(ValueError, match="source_version_changed"):
                        bridge._read_window(ref, version, raster, 0, 0, 1, 1)
                    source_version_rejected = True
                    # The active catalogued URI contains changed bytes and no longer
                    # has an eligible COG layout. A qualification cannot publish.
                    corrupt_output = output.parent / "corrupt-source"
                    with pytest.raises((ValueError, OSError)):
                        asyncio.run(bridge.qualify_ready_asset(**dict(args, output=corrupt_output)))
                    assert not corrupt_output.exists()
                    if consume is not None:
                        faults["corrupt"] = consume("corrupt")
                finally:
                    assert blob.upload_bytes(object_key, original, "image/tiff") == ref
                restored_version = raster.version(ref)
                assert raster.sha256(ref, restored_version) == manifest["source_cog_sha256"]
            return faults

        if advisor_witness is not None:
            assert remote_ready
            advisor_witness(
                catalogue=catalogue,
                bucket=bucket,
                prefix=prefix,
                output=output,
                anchor=anchor,
                exercise_faults=exercise_faults,
                raster=raster,
            )
        else:
            exercise_faults(None)
        # No credentials, URLs or customer data in evidence.
        report = {
            "result": "PASS_SCOPED",
            "scope": "synthetic loopback MinIO COG and direct Zarr read",
            "catalogue_owner": catalogue.label,
            "source_cog_sha256": manifest["source_cog_sha256"],
            "local_manifest_sha256": anchor,
            "zarr_object_count": len(before),
            "dask_executed_tasks": tasks_count,
            "recovery_dask_executed_tasks": recovery_tasks,
            "tampered_chunk_recovered_and_reread": True,
            "source_etag_checked": True,
            "actual_remote_ready_asset": remote_ready,
            "source_local_copy_removed": remote_ready and not source.exists(),
            "source_object_version": list(version),
            "changed_source_version_rejected": source_version_rejected,
            "tampered_chunk_rejected": True,
            "production_activation": False,
            "conditional_generation_marker_verified": remote_ready,
            "conflicting_marker_rejected": remote_ready,
            "atomic_multi_object_publication": False,
            **catalogue.report(),
        }
        if os.getenv("GEO_R14_S3_REPORT"):
            Path(os.environ["GEO_R14_S3_REPORT"]).write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, sort_keys=True))
