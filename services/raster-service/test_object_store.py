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


KEY = "field/ndvi_0123abcd.tif"


@pytest.fixture
def store(monkeypatch, tmp_path):
    """An image behind GDAL's /vsis3/, its store's answer (``status``) and the requests it got."""
    import numpy as np
    import rasterio

    path = tmp_path / "image.tif"
    with rasterio.open(
        path, "w", driver="GTiff", width=16, height=16, count=1, dtype="float32"
    ) as ds:
        ds.write(np.full((16, 16), 0.5, dtype="float32"), 1)
    seen = SimpleNamespace(status=200, asked=0)

    class Store(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.asked += 1
            body = path.read_bytes() if seen.status == 200 else b""
            span = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            total = len(body)
            if span and body:
                body = body[int(span[1]) : int(span[2] or total) + 1]
                self.send_response(206)
                end = int(span[1]) + len(body) - 1
                self.send_header("Content-Range", f"bytes {span[1]}-{end}/{total}")
            else:
                self.send_response(seen.status)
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
        bucket = f"images-{os.getpid()}-{id(path)}"
        for name, value in (
            ("S3_ENDPOINT", f"http://127.0.0.1:{server.server_port}"),
            ("S3_BUCKET", bucket),
            ("S3_ACCESS_KEY", "test"),
            ("S3_SECRET_KEY", "test"),
            ("S3_USE_SSL", "false"),
            ("S3_ALLOW_PLAINTEXT_LOOPBACK", "true"),
        ):
            monkeypatch.setattr(object_store, name, value)
        object_store.gdal_configure()
        seen.uri = object_store.to_gdal_path(f"s3://{bucket}/{KEY}")
        yield seen
        server.shutdown()


@pytest.mark.parametrize("status", [503, 500, 403, 404])
def test_a_store_that_failed_once_is_asked_again(store, status):
    """GDAL remembers a file it could not read, for as long as the process lives."""
    import rasterio

    store.status = status
    for _ in range(2):
        with pytest.raises(rasterio.errors.RasterioIOError):
            object_store.open_image(store.uri, OVERVIEW_LEVEL="NONE")
    store.status = 200
    with object_store.open_image(store.uri) as ds:
        assert ds.read(1).mean() == 0.5
    asked = store.asked
    with object_store.open_image(store.uri) as ds:
        assert ds.read(1).mean() == 0.5
    assert store.asked == asked, "what was read is kept: tiles of one image do not wait in turn"


def test_the_open_that_forgets_is_short_and_silent(monkeypatch):
    """The caller learns of its own failure, and waits for no more than one short try."""
    import rasterio

    path, tries = "/vsis3/bucket/f.tif", []

    def fails(asked, **options):
        limits = ("MAX_RETRY", "TIMEOUT", "CONNECTTIMEOUT")
        env = rasterio.env.getenv() if rasterio.env.hasenv() else {}
        said = {k.removeprefix("GDAL_HTTP_"): str(v) for k, v in env.items()}
        kept_out = env.get("CPL_VSIL_CURL_NON_CACHED")
        tries.append((asked, options, kept_out, [said.get(name) for name in limits]))
        if len(tries) > 1:
            raise ValueError("another trouble")
        raise rasterio.errors.RasterioIOError("the caller's own")

    monkeypatch.setattr(rasterio, "open", fails)
    with pytest.raises(rasterio.errors.RasterioIOError, match="the caller's own"):
        object_store.open_image(path, OVERVIEW_LEVEL="NONE")
    assert tries[0] == (path, {"OVERVIEW_LEVEL": "NONE"}, None, [None] * 3)
    assert tries[1:] == [(path, {}, path, ["0", "5", "5"])]


def test_a_file_that_is_no_image_is_opened_once(tmp_path, monkeypatch):
    import rasterio

    broken, calls, real = tmp_path / "broken.tif", [], rasterio.open
    broken.write_bytes(b"x")
    monkeypatch.setattr(rasterio, "open", lambda *a, **k: calls.append(a) or real(*a, **k))
    with pytest.raises(rasterio.errors.RasterioIOError):
        object_store.open_image(str(broken))
    assert len(calls) == 1


def test_operator_ca_precedence(monkeypatch, tmp_path, caplog):
    curl, worker = str(tmp_path / "curl.pem"), str(tmp_path / "worker.pem")
    for path in (curl, worker):
        open(path, "w").close()

    def chosen(**said):
        for name in ("GDAL_CURL_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE"):
            monkeypatch.delenv(name, raising=False)
        for name, value in said.items():
            monkeypatch.setenv(name, value)
        object_store.gdal_http_defaults()
        return os.environ.get("GDAL_CURL_CA_BUNDLE")

    assert chosen(SSL_CERT_FILE=worker) == worker
    assert chosen(SSL_CERT_FILE=worker, CURL_CA_BUNDLE="") == worker  # names no bundle
    assert chosen(SSL_CERT_FILE=worker, CURL_CA_BUNDLE=curl) == curl
    assert chosen(GDAL_CURL_CA_BUNDLE="explicit.pem", CURL_CA_BUNDLE=curl) == "explicit.pem"
    assert chosen() is chosen(CURL_CA_BUNDLE="", SSL_CERT_FILE="") is None and not caplog.records
    # A path that is no file would make GDAL refuse every connection.
    assert chosen(CURL_CA_BUNDLE=str(tmp_path), SSL_CERT_FILE=worker) == worker
    assert chosen(SSL_CERT_FILE=worker + ".gone") is None
    assert [r.getMessage().split()[0] for r in caplog.records] == [
        "CURL_CA_BUNDLE",
        "SSL_CERT_FILE",
    ]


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
