"""اختبارات وحدة لـobject_store — لا تتطلّب S3 حيّاً.

تُثبت: (١) تحويل URI إلى مسار GDAL (s3://→/vsis3/، file://→مسار، خام كما هو)؛
(٢) عند عدم ضبط S3: enabled()=False وupload_cog يتدهور إلى file://؛
(٣) exists_locally يؤجّل s3:// (True) ويفحص file:// على القرص.
"""

import contextlib
import errno
import hashlib
import os
import re
import subprocess
import sys
import threading
import time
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


def write_image(path, value):
    import numpy as np
    import rasterio

    shape = {"width": 16, "height": 16, "count": 1, "dtype": "float32"}
    with rasterio.open(path, "w", driver="GTiff", **shape) as ds:
        ds.write(np.full((16, 16), value, dtype="float32"), 1)


@pytest.fixture
def store(monkeypatch, tmp_path):
    """The files of ``tmp_path`` behind GDAL's /vsis3/, one image among them, the store's answer
    (``status``; ``cut``: it stops midway) and the requests it got."""
    path = tmp_path / os.path.basename(KEY)
    write_image(path, 0.5)
    seen = SimpleNamespace(status=200, asked=0, fails_after=None, cut=False, path=path)
    seen.hangs = seen.drips = 0
    seen.slow = {}  # file name: how long its first byte takes

    class Store(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            asked = tmp_path / os.path.basename(self.path.partition("?")[0])
            self.send_response(200)
            self.send_header("ETag", f'"{hashlib.sha256(asked.read_bytes()).hexdigest()}"')
            self.end_headers()
            self.close_connection = True

        def do_GET(self):
            seen.asked += 1
            time.sleep(seen.slow.get(os.path.basename(self.path.partition("?")[0]), seen.hangs))
            if seen.fails_after and seen.asked > seen.fails_after:
                seen.status = 503
            asked = tmp_path / os.path.basename(self.path.partition("?")[0])
            status = 404 if seen.status == 200 and not asked.exists() else seen.status
            body = asked.read_bytes() if status == 200 else b""
            span = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            total = len(body)
            if span and body:
                body = body[int(span[1]) : int(span[2] or total) + 1]
                self.send_response(206)
                end = int(span[1]) + len(body) - 1
                self.send_header("Content-Range", f"bytes {span[1]}-{end}/{total}")
            else:
                self.send_response(status)
                if status == 404:
                    body = b"<Error><Code>" + seen.gone + b"</Code></Error>"
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if seen.drips:
                for n in range(0, len(body), 64):
                    self.wfile.write(body[n : n + 64])
                    time.sleep(seen.drips)
            else:
                self.wfile.write(body[: len(body) // 2] if seen.cut else body)
            self.close_connection = True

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
        seen.bucket, seen.gone = bucket, b"NoSuchKey"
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


def mean_of(opened):
    with opened as ds:
        return round(float(ds.read(1).mean()), 4)


def test_what_is_decided_on_is_what_the_store_holds_now(store):
    """GDAL has read the image, and answers from then on without asking the store. TEST_ONLY"""
    assert mean_of(object_store.open_image(store.uri)) == 0.5
    write_image(store.path, 0.7)
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.7
    store.path.unlink()
    with pytest.raises(FileNotFoundError):
        mean_of(object_store.open_to_decide(store.uri))
    store.gone = b"NoSuchBucket"  # the settings are wrong; nothing is known of the image
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri))
    for status in (403, 500, 503):
        store.status = status
        with pytest.raises(ConnectionError):
            mean_of(object_store.open_to_decide(store.uri))
    assert mean_of(object_store.open_image(store.uri)) == 0.5, "to look at, it is still there"


def test_an_answer_cut_off_midway_is_no_image_and_is_not_remembered(store):
    store.cut = True
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri))
    store.cut = False
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5


def test_a_store_that_hangs_holds_one_reader_and_not_the_next(store, monkeypatch):
    fast = {"connect_timeout": 1, "read_timeout": 0.2, "retries": {"total_max_attempts": 1}}
    monkeypatch.setattr(object_store, "DECISION_LIMITS", fast)
    monkeypatch.setattr(object_store, "SILENT_FOR_S", 1)
    store.hangs = 1.5
    for _ in range(3):
        with pytest.raises(ConnectionError):
            mean_of(object_store.open_to_decide(store.uri))
    assert store.asked == 1
    store.hangs = 0
    time.sleep(1.1)
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    store.status = 503  # an answer, and a quick one: the next reader asks again
    for asked in (3, 4):
        with pytest.raises(ConnectionError):
            mean_of(object_store.open_to_decide(store.uri))
        assert store.asked == asked


def test_one_slow_image_does_not_refuse_the_others(store, monkeypatch):
    fast = {"connect_timeout": 1, "read_timeout": 0.5, "retries": {"total_max_attempts": 1}}
    monkeypatch.setattr(object_store, "DECISION_LIMITS", fast)
    write_image(store.path.with_name("slow.tif"), 0.1)
    store.slow["slow.tif"] = 1.5
    slow, said = store.uri.rpartition("/")[0] + "/slow.tif", []

    def read_slow():
        with pytest.raises(ConnectionError):
            mean_of(object_store.open_to_decide(slow))
        said.append("refused")

    reader = threading.Thread(target=read_slow)
    reader.start()
    time.sleep(0.2)
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    reader.join()
    assert said == ["refused"]
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5


def test_a_store_that_falls_silent_after_an_answer_is_silent(store, monkeypatch):
    """An image that came while this read waited, but before its last attempt, tells nothing."""
    twice = {"connect_timeout": 1, "read_timeout": 0.4, "retries": {"total_max_attempts": 2}}
    monkeypatch.setattr(object_store, "DECISION_LIMITS", twice)
    folder = store.uri.rpartition("/")[0]
    store.slow["slow.tif"] = 3
    reader = threading.Thread(target=lambda: pytest.raises(ConnectionError, read, "slow.tif"))

    def read(name):
        return mean_of(object_store.open_to_decide(f"{folder}/{name}"))

    reader.start()
    time.sleep(0.1)
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    reader.join()
    asked = store.asked
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri))
    assert store.asked == asked
    # Another store is another matter, also when the first one answered a moment ago.
    object_store._answered_at[object_store._settings()] = time.monotonic()
    monkeypatch.setattr(object_store, "S3_REGION", "elsewhere")
    with pytest.raises(ConnectionError):
        read("slow.tif")
    with pytest.raises(ConnectionError, match="a moment ago"):
        mean_of(object_store.open_to_decide(store.uri))


def test_an_image_that_hangs_is_not_waited_for_twice_while_others_come(store, monkeypatch):
    fast = {"connect_timeout": 1, "read_timeout": 0.4, "retries": {"total_max_attempts": 1}}
    monkeypatch.setattr(object_store, "DECISION_LIMITS", fast)
    monkeypatch.setattr(object_store, "SILENT_FOR_S", 1)
    slow = store.uri.rpartition("/")[0] + "/slow.tif"
    write_image(store.path.with_name("slow.tif"), 0.1)
    store.slow["slow.tif"] = 1
    object_store._answered_at[object_store._settings()] = time.monotonic() + 60  # others come
    object_store._silent_until["long ago"] = 0
    with pytest.raises(ConnectionError, match="did not answer$"):
        mean_of(object_store.open_to_decide(slow))
    assert "long ago" not in object_store._silent_until
    asked = store.asked
    with pytest.raises(ConnectionError, match="a moment ago"):
        mean_of(object_store.open_to_decide(slow))
    assert store.asked == asked
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    time.sleep(1)
    store.slow.clear()
    assert abs(mean_of(object_store.open_to_decide(slow)) - 0.1) < 1e-6
    assert not [one for one in object_store._silent_until if slow in one]


def test_a_decision_still_asks_for_an_image_the_map_gave_up(store, monkeypatch):
    once = {"connect_timeout": 1, "retries": {"total_max_attempts": 1}}
    monkeypatch.setattr(object_store, "READ_LIMITS", once | {"read_timeout": 0.2})
    monkeypatch.setattr(object_store, "DECISION_LIMITS", once | {"read_timeout": 1})
    object_store._answered_at[object_store._settings()] = time.monotonic() + 60  # others come
    store.hangs = 0.5
    for said in ("did not answer$", "a moment ago"):
        with pytest.raises(ConnectionError, match=said):
            mean_of(object_store.open_to_decide(store.uri, within=10))
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    store.hangs = 2
    with pytest.raises(ConnectionError, match="did not answer$"):
        mean_of(object_store.open_to_decide(store.uri))
    with pytest.raises(ConnectionError, match="a moment ago"):  # it would wait less, in vain
        mean_of(object_store.open_to_decide(store.uri, within=10))


def test_an_answer_ends_the_silence(store, monkeypatch):
    """A read begun before the store fell silent, and answered since, tells that it is back."""
    object_store._silent_until[object_store._settings()] = 0
    real = object_store._reader

    def while_waiting(limits=None):
        object_store._silent_until[object_store._settings()] = time.monotonic() + 60
        return real(limits)

    monkeypatch.setattr(object_store, "_reader", while_waiting)
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    monkeypatch.setattr(object_store, "_reader", real)
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5


def test_a_store_that_does_not_connect_is_silent_and_another_is_not(store, monkeypatch):
    from botocore.exceptions import ConnectTimeoutError

    asked = []

    def unreachable(limits=None):
        asked.append(limits["read_timeout"])
        raise ConnectTimeoutError(endpoint_url="http://store.invalid")

    with monkeypatch.context() as down:
        down.setattr(object_store, "_reader", unreachable)
        for within in (60, 10):
            with pytest.raises(ConnectionError):
                mean_of(object_store.open_to_decide(store.uri, within=within))
    assert asked == [object_store.DECISION_LIMITS["read_timeout"]]
    left = object_store._silent_until[object_store._settings()] - time.monotonic()
    assert 8 < left <= 10
    monkeypatch.setattr(object_store, "S3_REGION", "elsewhere")
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5


def test_a_decision_waits_longer_for_the_first_byte_than_the_map(store, monkeypatch):
    once = {"connect_timeout": 1, "retries": {"total_max_attempts": 1}}
    monkeypatch.setattr(object_store, "READ_LIMITS", once | {"read_timeout": 0.2})
    monkeypatch.setattr(object_store, "DECISION_LIMITS", once | {"read_timeout": 3})
    store.hangs = 0.6
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri, within=10))


def test_an_image_that_comes_too_slowly_is_given_up(store):
    store.path.write_bytes(bytes(200_000))
    store.drips = 0.001
    begun = time.monotonic()
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri, within=0.2))
    assert time.monotonic() - begun < 3


def test_the_map_is_answered_before_the_browser_gives_up():
    limits, last = object_store.READ_LIMITS, object_store._ASK_ONCE
    once = limits["connect_timeout"] + limits["read_timeout"]
    assert limits["retries"]["total_max_attempts"] * once <= 12
    decided = object_store.DECISION_LIMITS
    assert decided["retries"]["total_max_attempts"] * decided["read_timeout"] <= 12
    assert int(last["GDAL_HTTP_TIMEOUT"]) <= 2


def test_what_is_remembered_is_looked_at_without_waiting(monkeypatch):
    """TEST_ONLY"""
    import rasterio

    seen = []

    def opened(path):
        seen.append(rasterio.env.getenv().get("GDAL_HTTP_TIMEOUT"))
        return contextlib.nullcontext("image")

    monkeypatch.setattr(object_store, "open_image", opened)
    with object_store.open_remembered("/vsis3/b/k.tif") as image:
        assert (image, str(seen[0])) == ("image", "2")


def test_one_client_reads_every_image_and_waits_for_a_short_time(store, monkeypatch):
    made, real = [], object_store._client
    monkeypatch.setattr(object_store, "_client", lambda **k: made.append(k) or real(**k))
    for _ in range(3):
        assert mean_of(object_store.open_to_decide(store.uri)) == 0.5
    assert made == [object_store.DECISION_LIMITS]
    for _ in range(2):
        assert mean_of(object_store.open_to_decide(store.uri, within=10)) == 0.5
    assert made == [object_store.DECISION_LIMITS, object_store.READ_LIMITS]
    store.status, store.asked = 503, 0
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri))
    assert store.asked == 2
    monkeypatch.setattr(object_store, "S3_SECRET_KEY", "another")  # not kept with the old key
    store.status = 200
    assert mean_of(object_store.open_to_decide(store.uri)) == 0.5 and len(made) == 3
    assert [key[0] for key in object_store._readers] == [object_store._settings()]


def test_an_inspection_measures_the_image_it_took_the_digest_of(store):
    """GDAL remembers the image that was there before. TEST_ONLY"""
    import rasterio
    from routers import drone_quality_records

    def put(metres):
        shape = {"width": 16, "height": 16, "count": 1, "dtype": "float32", "crs": "EPSG:32638"}
        placed = rasterio.transform.from_origin(400000, 1700000, metres, metres)
        with rasterio.open(store.path, "w", driver="GTiff", transform=placed, **shape):
            pass

    put(0.5)
    with object_store.open_image(store.uri):
        pass
    put(5)
    found = drone_quality_records.measured(f"s3://{store.bucket}/{KEY}")
    assert found["product_sha256"] == hashlib.sha256(store.path.read_bytes()).hexdigest()
    assert found["pixel_width_m"] == pytest.approx(5, rel=0.01)


def test_a_full_disk_here_is_told_from_a_store_that_is_down(store, monkeypatch, caplog):
    def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(object_store.shutil, "copyfileobj", full)
    with pytest.raises(ConnectionError):
        mean_of(object_store.open_to_decide(store.uri))
    assert f"errno {errno.ENOSPC}" in caplog.text


def test_a_local_image_is_opened_where_it_lies(tmp_path):
    write_image(tmp_path / "local.tif", 0.4)
    with object_store.open_to_decide(str(tmp_path / "local.tif")) as ds:
        assert ds.name == str(tmp_path / "local.tif")


def test_readers_side_by_side_while_the_store_fails_and_returns(store):
    """Eight threads, as many as the service reads with. Whoever fails clears what is remembered
    while others read: nobody gets a wrong pixel, and once the store is back nobody fails."""
    from concurrent.futures import ThreadPoolExecutor

    import rasterio

    shown = [store.uri.replace("ndvi_", f"ndvi_{n}_") for n in range(4)]
    values = {uri: round(0.1 * (n + 1), 4) for n, uri in enumerate(shown)}
    for uri, value in values.items():
        write_image(store.path.parent / os.path.basename(uri), value)

    def read(turn):
        uri = shown[turn % 4]
        opened = object_store.open_to_decide if turn % 8 > 3 else object_store.open_image
        try:
            return mean_of(opened(uri)) == values[uri]
        except (rasterio.errors.RasterioIOError, ConnectionError):
            return None

    with ThreadPoolExecutor(8) as readers:
        store.status = 503
        assert set(readers.map(read, range(32))) == {None}
        turns = [readers.submit(read, turn) for turn in range(200)]
        store.status = 200
        assert False not in {turn.result() for turn in turns}
        list(readers.map(read, range(8)))  # a failure from before the return is dropped here
        assert set(readers.map(read, range(64))) == {True}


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
    assert tries[1:] == [(path, {}, path, ["0", "2", "2"])]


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
        names = ("GDAL_CURL_CA_BUNDLE", "AWS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE")
        for name in names:
            monkeypatch.delenv(name, raising=False)
        for name, value in said.items():
            monkeypatch.setenv(name, value)
        object_store.gdal_http_defaults()
        return os.environ.get("GDAL_CURL_CA_BUNDLE")

    assert chosen(SSL_CERT_FILE=worker) == worker
    assert chosen(SSL_CERT_FILE=worker, CURL_CA_BUNDLE="") == worker  # names no bundle
    assert chosen(SSL_CERT_FILE=worker, CURL_CA_BUNDLE=curl) == curl
    assert os.environ["AWS_CA_BUNDLE"] == curl, "the client that reads to decide trusts it too"
    assert chosen(GDAL_CURL_CA_BUNDLE="explicit.pem", CURL_CA_BUNDLE=curl) == "explicit.pem"
    assert os.environ["AWS_CA_BUNDLE"] == "explicit.pem"
    assert chosen(AWS_CA_BUNDLE="own.pem", CURL_CA_BUNDLE=curl) == curl
    assert os.environ["AWS_CA_BUNDLE"] == "own.pem"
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
