"""اختبارات وحدة لـobject_store — لا تتطلّب S3 حيّاً.

تُثبت: (١) تحويل URI إلى مسار GDAL (s3://→/vsis3/، file://→مسار، خام كما هو)؛
(٢) عند عدم ضبط S3: enabled()=False وupload_cog يتدهور إلى file://؛
(٣) exists_locally يؤجّل s3:// (True) ويفحص file:// على القرص.
"""

import io
import os
import re
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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


KEY = "field/ndvi_0123abcd.tif"


class _Refused(Exception):
    def __init__(self, status):
        super().__init__(f"store answered {status}")
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


@pytest.fixture
def store(monkeypatch):
    """A bucket in memory that honours If-None-Match, as the MinIO that compose pins does. TEST_ONLY"""
    held = types.SimpleNamespace(objects={}, answer=None, busy=0, tries=0, waits=[])

    def put_object(Bucket, Key, Body, IfNoneMatch=None):  # noqa: N803
        held.tries += 1
        if held.answer:
            raise _Refused(held.answer)
        if held.busy >= held.tries:
            Body.read()  # what a refused attempt has read must be sent again by the next one
            raise _Refused(409)
        if IfNoneMatch == "*" and Key in held.objects:
            raise _Refused(412)
        held.objects[Key] = Body.read()

    client = types.SimpleNamespace(
        head_bucket=lambda **_: None,
        put_object=put_object,
        get_object=lambda Bucket, Key: {"Body": io.BytesIO(held.objects[Key])},  # noqa: N803
        upload_file=lambda path, bucket, key: put_object(bucket, key, open(path, "rb")),
    )
    monkeypatch.setattr(time, "sleep", held.waits.append)
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: client))
    config = types.SimpleNamespace(Config=lambda **_: None)
    monkeypatch.setitem(sys.modules, "botocore", types.SimpleNamespace(client=config))
    monkeypatch.setitem(sys.modules, "botocore.client", config)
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


def _file(tmp_path, content):
    path = tmp_path / "image.tif"
    path.write_bytes(content)
    return str(path)


def test_an_ndvi_name_is_written_once(store, tmp_path):
    """Figures prepared from such an image are given out by its name, without opening it."""
    assert object_store.upload_cog(_file(tmp_path, b"first"), KEY) == f"s3://images/{KEY}"
    with pytest.raises(object_store.ObjectStoreUploadError, match="already holds another image"):
        object_store.upload_cog(_file(tmp_path, b"second"), KEY)
    assert store.objects == {KEY: b"first"}


def test_an_upload_whose_answer_was_lost_is_not_a_failure(store, tmp_path):
    """boto3 sends it again and finds what it stored itself the first time."""
    store.objects[KEY] = b"mine"
    assert object_store.upload_cog(_file(tmp_path, b"mine"), KEY) == f"s3://images/{KEY}"


@pytest.mark.parametrize("already", [None, b"mine", b"another"])
def test_a_store_busy_with_the_same_name_is_asked_again(store, tmp_path, already):
    """S3 answers 409 while another write of the name is under way, and asks for a repeat."""
    store.busy = 2
    if already:
        store.objects[KEY] = already
    if already == b"another":
        with pytest.raises(object_store.ObjectStoreUploadError, match="already holds another"):
            object_store.upload_cog(_file(tmp_path, b"mine"), KEY)
    else:
        assert object_store.upload_cog(_file(tmp_path, b"mine"), KEY) == f"s3://images/{KEY}"
    assert store.objects == {KEY: already or b"mine"}
    assert (store.tries, len(store.waits)) == (3, 2) and min(store.waits) > 0


def test_a_store_that_stays_busy_ends_in_a_named_error(store, tmp_path):
    store.answer = 409
    with pytest.raises(object_store.ObjectStoreUploadError, match="409 to 4 attempts"):
        object_store.upload_cog(_file(tmp_path, b"first"), KEY)
    assert store.objects == {} and store.tries == 4 and sum(store.waits) < 5


@pytest.mark.parametrize("status", [400, 501])
def test_a_store_that_cannot_write_once_is_named(store, tmp_path, status):
    store.answer = status
    with pytest.raises(object_store.ObjectStoreUploadError, match=f"{status}.*If-None-Match"):
        object_store.upload_cog(_file(tmp_path, b"first"), KEY)
    store.answer = 503
    with pytest.raises(object_store.ObjectStoreUploadError) as other:
        object_store.upload_cog(_file(tmp_path, b"first"), KEY)
    assert "503" in str(other.value) and "If-None-Match" not in str(other.value)


def test_a_store_that_failed_once_is_asked_again(monkeypatch, tmp_path):
    """GDAL remembers a file it could not read, for as long as the process lives."""
    import numpy as np
    import rasterio

    path = tmp_path / "image.tif"
    with rasterio.open(
        path, "w", driver="GTiff", width=16, height=16, count=1, dtype="float32"
    ) as ds:
        ds.write(np.full((16, 16), 0.5, dtype="float32"), 1)
    status, bucket = [503], f"images-{os.getpid()}-{id(path)}"

    class Store(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = path.read_bytes() if status[0] == 200 else b""
            span = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            total = len(body)
            if span and body:
                body = body[int(span[1]) : int(span[2] or total) + 1]
                self.send_response(206)
                end = int(span[1]) + len(body) - 1
                self.send_header("Content-Range", f"bytes {span[1]}-{end}/{total}")
            else:
                self.send_response(status[0])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Store) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for name in list(os.environ):  # what gdal_configure() sets is taken back afterwards
            if name.startswith(("AWS_", "CPL_VSIL", "GDAL_")):
                monkeypatch.setenv(name, os.environ[name])
        for name in ("AWS_S3_ENDPOINT", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_HTTPS"):
            monkeypatch.setenv(name, "")
        for name in ("AWS_DEFAULT_REGION", "AWS_VIRTUAL_HOSTING", "GDAL_DISABLE_READDIR_ON_OPEN"):
            monkeypatch.setenv(name, "")
        monkeypatch.setenv("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", "")
        monkeypatch.setenv("GDAL_HTTP_MAX_RETRY", "0")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        for name, value in (
            ("S3_ENDPOINT", f"http://127.0.0.1:{server.server_port}"),
            ("S3_BUCKET", bucket),
            ("S3_ACCESS_KEY", "test"),
            ("S3_SECRET_KEY", "test"),
            ("S3_USE_SSL", "false"),
            ("S3_ALLOW_PLAINTEXT_LOOPBACK", "true"),
        ):
            monkeypatch.setattr(object_store, name, value)
        monkeypatch.setenv("CPL_VSIL_CURL_NON_CACHED", "/vsis3/an-operator-s/")
        object_store.gdal_configure()
        object_store.gdal_configure()  # on import and again at startup
        listed = os.environ["CPL_VSIL_CURL_NON_CACHED"]
        assert listed == f"/vsis3/an-operator-s/:/vsis3/{bucket}/"
        uri = object_store.to_gdal_path(f"s3://{bucket}/{KEY}")
        with pytest.raises(rasterio.errors.RasterioIOError):
            rasterio.open(uri)
        status[0] = 200
        with rasterio.open(uri) as ds:
            assert ds.read(1).mean() == 0.5
        server.shutdown()


if __name__ == "__main__":
    test_to_gdal_path()
    test_disabled_behavior()
    test_exists_locally()
    print("ALL OBJECT_STORE ASSERTIONS PASSED")


def test_operator_ca_precedence(monkeypatch):
    monkeypatch.delenv("GDAL_CURL_CA_BUNDLE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", "worker.pem")
    object_store.gdal_http_defaults()
    assert os.environ["GDAL_CURL_CA_BUNDLE"] == "worker.pem"
    monkeypatch.delenv("GDAL_CURL_CA_BUNDLE")
    monkeypatch.setenv("CURL_CA_BUNDLE", "")  # set to nothing names no bundle
    object_store.gdal_http_defaults()
    assert os.environ["GDAL_CURL_CA_BUNDLE"] == "worker.pem"
    monkeypatch.delenv("GDAL_CURL_CA_BUNDLE")
    monkeypatch.setenv("CURL_CA_BUNDLE", "curl.pem")
    object_store.gdal_http_defaults()
    assert os.environ["GDAL_CURL_CA_BUNDLE"] == "curl.pem"
    monkeypatch.setenv("GDAL_CURL_CA_BUNDLE", "explicit.pem")
    object_store.gdal_http_defaults()
    assert os.environ["GDAL_CURL_CA_BUNDLE"] == "explicit.pem"


def test_the_service_gives_gdal_the_operators_ca():
    """Rasterio names certifi's bundle when it is imported, unless one is named already: the
    service has to load this module first."""
    env = {**os.environ, "SSL_CERT_FILE": os.path.abspath(__file__)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, sys.path))
    for name in ("GDAL_CURL_CA_BUNDLE", "CURL_CA_BUNDLE"):
        env.pop(name, None)
    said = subprocess.run(
        [sys.executable, "-c", "import main, os; print(os.environ['GDAL_CURL_CA_BUNDLE'])"],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert said.stdout.splitlines()[-1:] == [env["SSL_CERT_FILE"]], said.stderr[-2000:]


@pytest.mark.parametrize("suffix", [b"x", b"", b"xy", b"y"])
def test_collision_streams_and_closes(tmp_path, suffix):
    class ShortReads(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 1024 * 1024
            return super().read(min(size, 8191))

    class Occupied:
        def put_object(self, **kwargs):
            raise _Refused(412)

        def get_object(self, **kwargs):
            return {"Body": stream}

    prefix = b"a" * (2 * 1024 * 1024)
    local = tmp_path / "input.tif"
    local.write_bytes(prefix + b"x")
    stream = ShortReads(prefix + suffix)
    if suffix == b"x":
        object_store._write_once(Occupied(), local, "occupied")
    else:
        with pytest.raises(object_store.ObjectStoreUploadError, match="another image"):
            object_store._write_once(Occupied(), local, "occupied")
    assert stream.closed
