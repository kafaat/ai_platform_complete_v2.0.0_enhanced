"""اختبارات وحدة لـobject_store — لا تتطلّب S3 حيّاً.

تُثبت: (١) تحويل URI إلى مسار GDAL (s3://→/vsis3/، file://→مسار، خام كما هو)؛
(٢) عند عدم ضبط S3: enabled()=False وupload_cog يتدهور إلى file://؛
(٣) exists_locally يؤجّل s3:// (True) ويفحص file:// على القرص.
"""

import io
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# تأكّد أنّ بيئة S3 غير مضبوطة قبل استيراد الموديول (كي يكون enabled()=False).
for _k in ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
    os.environ.pop(_k, None)

import object_store  # noqa: E402


def test_to_gdal_path():
    assert object_store.to_gdal_path("s3://b/k") == "/vsis3/b/k"
    assert object_store.to_gdal_path("file:///tmp/x") == "/tmp/x"
    assert object_store.to_gdal_path("/tmp/y") == "/tmp/y"
    print("✓ to_gdal_path: s3://→/vsis3/، file://→مسار، خام كما هو")


def test_disabled_behavior():
    assert object_store.enabled() is False, "يجب أن يكون S3 معطّلاً دون ضبط S3_*"
    assert object_store.upload_cog("/tmp/z.tif", "k") == "file:///tmp/z.tif", (
        "عند التعطيل يجب أن يُرجِع upload_cog مسار file:// كما هو"
    )
    print("✓ معطّل: enabled()=False وupload_cog يتدهور إلى file:///tmp/z.tif")


def test_exists_locally():
    assert object_store.exists_locally("s3://b/k") is True, "s3:// يُؤجَّل (True)"
    assert object_store.exists_locally("file:///nope") is False, "file:// مفقود → False"
    print("✓ exists_locally: s3://→True (مؤجَّل)، file:///nope→False")


# Reconciled from #2094: a native NDVI key is immutable in object storage.
class _StoreRefusal(Exception):
    def __init__(self, status):
        super().__init__("private SDK context must not escape")
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


@pytest.fixture
def immutable_bucket(monkeypatch):
    held = SimpleNamespace(objects={}, attempts=0, busy=0, refusal=None, waits=[], closed=[])

    class Body(io.BytesIO):
        def close(self):
            held.closed.append(True)
            super().close()

    def put_object(*, Bucket, Key, Body, IfNoneMatch=None):  # noqa: N803
        held.attempts += 1
        payload = Body.read()
        if held.refusal:
            raise _StoreRefusal(held.refusal)
        if held.attempts <= held.busy:
            raise _StoreRefusal(409)
        if IfNoneMatch == "*" and Key in held.objects:
            raise _StoreRefusal(412)
        held.objects[Key] = payload

    def upload_file(path, bucket, key):
        with open(path, "rb") as stream:
            put_object(Bucket=bucket, Key=key, Body=stream)

    client = SimpleNamespace(
        head_bucket=lambda **_: None,
        put_object=put_object,
        get_object=lambda **kw: {"Body": Body(held.objects[kw["Key"]])},
        upload_file=upload_file,
    )
    monkeypatch.setattr(object_store, "_client", lambda: client)
    for name, value in (
        ("S3_ENDPOINT", "http://127.0.0.1:9000"),
        ("S3_BUCKET", "images"),
        ("S3_ACCESS_KEY", "test"),
        ("S3_SECRET_KEY", "test"),
        ("S3_USE_SSL", "false"),
        ("S3_ALLOW_PLAINTEXT_LOOPBACK", "true"),
        ("S3_ALLOW_FILE_FALLBACK", "false"),
    ):
        monkeypatch.setattr(object_store, name, value)
    return held


def _write_local(tmp_path, payload):
    path = tmp_path / "image.tif"
    path.write_bytes(payload)
    return str(path)


_NATIVE_NDVI = f"field/ndvi_{123:032x}.tif"
_LEGACY_NDVI = "field/ndvi_0123abcd.tif"


@pytest.mark.parametrize("key", [_NATIVE_NDVI, _LEGACY_NDVI])
def test_ndvi_name_never_overwrites_different_image(immutable_bucket, tmp_path, key):
    assert object_store.upload_cog(_write_local(tmp_path, b"first"), key) == f"s3://images/{key}"
    with pytest.raises(object_store.ObjectStoreUploadError):
        object_store.upload_cog(_write_local(tmp_path, b"second"), key)
    assert immutable_bucket.objects == {key: b"first"}
    assert immutable_bucket.closed == [True]


def test_ndvi_same_bytes_retry_is_idempotent(immutable_bucket, tmp_path):
    key = _NATIVE_NDVI
    immutable_bucket.objects[key] = b"same"
    assert object_store.upload_cog(_write_local(tmp_path, b"same"), key) == f"s3://images/{key}"
    assert immutable_bucket.objects == {key: b"same"}
    assert immutable_bucket.closed == [True]


@pytest.mark.parametrize("status", [400, 501, 503])
def test_ndvi_failed_conditional_write_is_sanitized(immutable_bucket, tmp_path, status):
    immutable_bucket.refusal = status
    with pytest.raises(object_store.ObjectStoreUploadError) as exc:
        object_store.upload_cog(_write_local(tmp_path, b"mine"), _NATIVE_NDVI)
    assert "private SDK context" not in str(exc.value)
    assert exc.value.__context__ is None
    assert immutable_bucket.objects == {}


def test_ndvi_busy_retries_without_overwrite(immutable_bucket, tmp_path, monkeypatch):
    import time

    immutable_bucket.busy = 2
    monkeypatch.setattr(time, "sleep", immutable_bucket.waits.append)
    object_store.upload_cog(_write_local(tmp_path, b"mine"), _NATIVE_NDVI)
    assert immutable_bucket.objects == {_NATIVE_NDVI: b"mine"}
    assert immutable_bucket.attempts == 3 and len(immutable_bucket.waits) == 2


@pytest.mark.parametrize("left,right", [(b"prefix", b"prefix-tail"), (b"prefix-tail", b"prefix")])
def test_ndvi_same_prefix_different_length_is_rejected(immutable_bucket, tmp_path, left, right):
    key = _NATIVE_NDVI
    immutable_bucket.objects[key] = left
    with pytest.raises(object_store.ObjectStoreUploadError):
        object_store.upload_cog(_write_local(tmp_path, right), key)
    assert immutable_bucket.objects == {key: left}
    assert immutable_bucket.closed == [True]


def test_ndvi_busy_exhausts_bounded_retries(immutable_bucket, tmp_path, monkeypatch):
    import time

    immutable_bucket.busy = 100
    monkeypatch.setattr(time, "sleep", immutable_bucket.waits.append)
    with pytest.raises(object_store.ObjectStoreUploadError):
        object_store.upload_cog(_write_local(tmp_path, b"mine"), _NATIVE_NDVI)
    assert immutable_bucket.objects == {}
    assert immutable_bucket.attempts == 4 and sum(immutable_bucket.waits) < 5


def test_other_object_name_keeps_existing_upload_behavior(immutable_bucket, tmp_path):
    key = "field/truecolor_0123abcd.tif"
    object_store.upload_cog(_write_local(tmp_path, b"first"), key)
    object_store.upload_cog(_write_local(tmp_path, b"second"), key)
    assert immutable_bucket.objects == {key: b"second"}


@pytest.fixture
def zarr_identity():
    return {
        "tenant_id": "farm-a",
        "field_id": "field-1",
        "indicator": "NDVI",
        "acquisition_date": "2026-10-18",
        "asset_id": "a1",
        "row_version": 2,
        "scene_id": "S2-A",
        "geometry_revision": 3,
        "field_geometry_hash": "b" * 64,
        "algorithm_version": "v1",
        "qa_mask_version": "qa2",
    }


def test_zarr_publication_is_bound_to_identity_and_immutable(immutable_bucket, zarr_identity):
    client = object_store._client()
    anchor = "e" * 64

    def ready(identity, value):
        assert identity == zarr_identity
        assert value == anchor
        assert not immutable_bucket.objects
        return True

    key = object_store.commit_zarr_generation(client, zarr_identity, anchor, verify_ready=ready)
    assert immutable_bucket.objects == {key: anchor.encode("ascii")}
    reordered = dict(reversed(zarr_identity.items()))
    assert object_store.require_zarr_generation(client, reordered, anchor) == key
    assert immutable_bucket.closed == [True]
    for name in zarr_identity:
        changed = {**zarr_identity, name: "other"}
        assert object_store.zarr_commit_key(changed) != key
    # Retrying the same conditional write is allowed, replacing it is not.
    retry = dict(verify_ready=lambda *_: True)
    assert object_store.commit_zarr_generation(client, reordered, anchor, **retry) == key
    with pytest.raises(object_store.ObjectStoreUploadError):
        object_store.commit_zarr_generation(client, reordered, "d" * 64, **retry)
    assert immutable_bucket.objects == {key: anchor.encode("ascii")}


@pytest.mark.parametrize("corrupt", [b"d" * 64, b"e" * 63, b"e" * 65])
def test_zarr_read_refuses_corrupt_marker_and_closes_stream(
    immutable_bucket, zarr_identity, corrupt
):
    key = object_store.zarr_commit_key(zarr_identity)
    immutable_bucket.objects[key] = corrupt
    with pytest.raises(ValueError, match="zarr_commit_mismatch"):
        object_store.require_zarr_generation(object_store._client(), zarr_identity, "e" * 64)
    assert immutable_bucket.closed == [True]


@pytest.mark.parametrize("anchor", [None, "g" * 64, "a" * 63, "a" * 65])
def test_bad_zarr_anchor_is_rejected_before_upload(immutable_bucket, zarr_identity, anchor):
    with pytest.raises(ValueError, match="invalid_zarr_anchor"):
        object_store.commit_zarr_generation(
            object_store._client(), zarr_identity, anchor, verify_ready=lambda *_: True
        )
    assert immutable_bucket.attempts == 0


def test_zarr_refuses_incomplete_scope_unverified_content_and_fallback(
    immutable_bucket, zarr_identity, monkeypatch
):
    for identity in (dict(zarr_identity, tenant_id=""), dict(zarr_identity, extra=1)):
        with pytest.raises(ValueError, match="incomplete_zarr_identity"):
            object_store.zarr_commit_key(identity)
    args = (object_store._client(), zarr_identity, "d" * 64)
    with pytest.raises(ValueError, match="unverified_zarr_generation"):
        object_store.commit_zarr_generation(*args, verify_ready=lambda *_: 1)
    monkeypatch.setattr(object_store, "S3_ALLOW_FILE_FALLBACK", "true")
    with pytest.raises(object_store.StoreUnavailable, match="conditional object store required"):
        object_store.commit_zarr_generation(*args, verify_ready=lambda *_: True)
    assert immutable_bucket.attempts == 0


if __name__ == "__main__":
    test_to_gdal_path()
    test_disabled_behavior()
    test_exists_locally()
    print("ALL OBJECT_STORE ASSERTIONS PASSED")
