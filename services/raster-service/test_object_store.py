"""اختبارات وحدة لـobject_store — لا تتطلّب S3 حيّاً.

تُثبت: (١) تحويل URI إلى مسار GDAL (s3://→/vsis3/، file://→مسار، خام كما هو)؛
(٢) عند عدم ضبط S3: enabled()=False وupload_cog يتدهور إلى file://؛
(٣) exists_locally يؤجّل s3:// (True) ويفحص file:// على القرص.
"""

import os
import re
import subprocess
import sys
import threading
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


@pytest.mark.parametrize("scheme", ["file://", ""])
def test_only_a_regular_file_is_here(tmp_path, scheme):
    """GDAL waits without end on a pipe that nobody writes to."""
    image, pipe = tmp_path / "image.tif", tmp_path / "pipe.tif"
    image.write_bytes(b"x")
    os.mkfifo(pipe)
    found = [object_store.exists_locally(f"{scheme}{p}") for p in (image, pipe, tmp_path)]
    assert found == [True, False, False]


if __name__ == "__main__":
    test_to_gdal_path()
    test_disabled_behavior()
    test_exists_locally()
    print("ALL OBJECT_STORE ASSERTIONS PASSED")
