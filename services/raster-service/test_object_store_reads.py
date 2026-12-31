"""Read real GeoTIFFs through a loopback S3 endpoint, with warm and concurrent readers."""

import inspect
import logging
import os
import re
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import numpy as np
import object_store
import pytest
import rasterio
from fastapi import HTTPException
from raster_security_context import safe_raster_source
from rasterio.io import MemoryFile
from rasterio.transform import from_origin


def image(value):
    with MemoryFile() as mem:
        with mem.open(
            driver="GTiff",
            width=1024,
            height=1024,
            count=1,
            dtype="uint8",
            tiled=True,
            blockxsize=128,
            blockysize=128,
            transform=from_origin(44, 14, 0.001, 0.001),
        ) as writer:
            writer.write(np.full((1024, 1024), value, dtype="uint8"), 1)
        return mem.read()


@pytest.fixture
def store(monkeypatch):
    s = SimpleNamespace(
        uri="s3://fields/field/ndvi.tif",
        data=image(17),
        etag='"v1"',
        head=200,
        get=206,
        reads=[],
        heads=[],
        reply_etag=None,
        bad_range=False,
    )

    class Store(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            s.heads.append(self.path)
            self.send_response(s.head)
            if s.head == 200:
                self.send_header("Content-Length", str(len(s.data)))
                if s.etag:
                    self.send_header("ETag", s.etag)
            self.end_headers()

        def do_GET(self):
            match = self.headers.get("If-Match")
            start, end = map(
                int, re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers["Range"]).groups()
            )
            s.reads.append((self.path, match, start, end))
            status = s.get if match == s.etag else 412
            self.send_response(status)
            body = b"<Error><Message>private-canary</Message></Error>"
            if status == 206:
                body = s.data[start : end + 1]
                self.send_header("ETag", s.reply_etag or s.etag)
                self.send_header(
                    "Content-Range", f"bytes {start}-{end}/{len(s.data) + s.bad_range}"
                )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Store) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        for key, value in {
            "S3_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
            "S3_BUCKET": "fields",
            "S3_ACCESS_KEY": "test",
            "S3_SECRET_KEY": "test",
            "S3_USE_SSL": "false",
            "S3_ALLOW_PLAINTEXT_LOOPBACK": "true",
        }.items():
            monkeypatch.setattr(object_store, key, value)
        monkeypatch.setenv("GDAL_HTTP_MAX_RETRY", "0")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        try:
            yield s
        finally:
            server.shutdown()
            thread.join()


def pixel(uri):
    with object_store.open_image(uri, OVERVIEW_LEVEL="NONE") as src:
        return int(src.read(1, window=((1014, 1015), (1021, 1022)))[0, 0])


@pytest.mark.parametrize(
    "stage, status, outage",
    [
        ("head", 503, True),
        ("head", 404, False),
        ("get", 503, True),
        ("get", 403, True),
        ("get", 404, False),
        ("get", 412, False),
    ],
)
def test_warm_image_cannot_answer_for_a_failed_store_or_missing_file(store, stage, status, outage):
    path = object_store.to_gdal_path(store.uri)
    assert pixel(path) == 17
    setattr(store, stage, status)
    for _ in range(2):
        with pytest.raises(OSError) as exc:
            pixel(path)
        assert isinstance(exc.value, object_store.StoreUnavailable) is outage
        assert "private-canary" not in str(exc.value)
    store.head, store.get = 200, 206
    store.etag, store.data = '"v2"', image(23)
    assert pixel(path) == 23
    assert len(store.heads) == 4
    assert store.reads[-1][1] == '"v2"'


@pytest.fixture(params=["native", "staged"])
def range_reader(monkeypatch, request):
    """Also exercise Rasterio's pre-opener API on an installation with opener support."""
    if request.param == "staged":
        real_open = rasterio.open

        def legacy(path, **options):
            assert "opener" not in options
            return real_open(path, **options)

        monkeypatch.setattr(rasterio, "open", legacy)
    return "opener" in inspect.signature(rasterio.open).parameters


def test_parallel_readers_each_check_the_same_uri_and_only_fetch_ranges(store, range_reader):
    barrier = threading.Barrier(4, timeout=15)

    def read(_):
        barrier.wait()
        with object_store.open_image(store.uri) as src:
            barrier.wait()
            return int(src.read(1, window=((0, 1), (0, 1)))[0, 0])

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(read, range(4))) == [17] * 4
    assert store.heads == ["/fields/field/ndvi.tif"] * 4
    assert len(store.reads) >= 4
    assert all(r[:2] == (store.heads[0], '"v1"') for r in store.reads)
    transferred = sum(end - start + 1 for _, _, start, end in store.reads)
    if range_reader:
        assert transferred < 4 * len(store.data)
    else:
        # Without the opener each reader stages exactly one private copy.
        assert transferred == 4 * len(store.data)


@pytest.mark.parametrize("failure", ["replace", "outage", "wrong_etag", "wrong_range"])
def test_a_failure_between_ranges_cannot_return_a_mixture_of_versions(
    store, failure, range_reader, monkeypatch
):
    # For older Rasterio the second range is fetched while staging, before yielding src.
    client = object_store._read_client()
    read = client.get_object

    def change_after_first_range(**kwargs):
        if len(store.reads) == 1:
            if failure == "replace":
                store.etag, store.data = '"v2"', image(29)
            elif failure == "outage":
                store.get = 503
            elif failure == "wrong_etag":
                store.reply_etag = '"unrelated"'
            else:
                store.bad_range = True
        return read(**kwargs)

    monkeypatch.setattr(client, "get_object", change_after_first_range)
    with pytest.raises(OSError) as exc:
        pixel(store.uri)
    assert isinstance(exc.value, object_store.StoreUnavailable) == (failure == "outage")
    assert len(store.reads) >= 2
    assert all(r[1] == '"v1"' for r in store.reads)


@pytest.mark.parametrize("invalid", [None, "*", 'W/"weak"', '"one", "two"'])
def test_no_etag_is_not_permission_to_read_an_unpinned_version(store, invalid):
    store.etag = invalid
    with pytest.raises(OSError, match="identity"):
        pixel(store.uri)
    assert not store.reads


def test_local_image_needs_no_store(monkeypatch, tmp_path):
    path = tmp_path / "field.tif"
    path.write_bytes(image(31))
    monkeypatch.setattr(object_store, "_read_client", lambda: pytest.fail("unexpected store call"))
    assert pixel(path) == 31
    path.unlink()
    with pytest.raises(rasterio.errors.RasterioIOError):
        pixel(path)


def test_transport_failure_is_not_an_absent_image(store, monkeypatch):
    def timeout(*args, **kwargs):
        raise TimeoutError("private-canary")

    monkeypatch.setattr(object_store._read_client(), "get_object", timeout)
    with pytest.raises(object_store.StoreUnavailable) as exc:
        pixel(store.uri)
    assert "private-canary" not in str(exc.value)


def test_legacy_reader_stages_a_private_file_only_until_close(store, monkeypatch):
    real_open = rasterio.open
    files = []

    def legacy(path, **options):
        assert "opener" not in options
        files.append(path)
        return real_open(path, **options)

    monkeypatch.setattr(rasterio, "open", legacy)
    assert pixel(store.uri) == 17
    assert len(files) == 1
    assert not os.path.exists(files[0])
    store.get = 503
    with pytest.raises(object_store.StoreUnavailable):
        pixel(store.uri)
    assert len(files) == 1


def test_store_client_respects_the_operator_without_mutating_gdal(store, monkeypatch):
    monkeypatch.setattr(object_store, "_image_client", lambda *args: args[-4:])
    for name in ("AWS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GDAL_CURL_CA_BUNDLE", "rasterio.pem")
    monkeypatch.setenv("GDAL_HTTP_CONNECTTIMEOUT", "4")
    monkeypatch.setenv("GDAL_HTTP_TIMEOUT", "7")
    monkeypatch.setenv("GDAL_HTTP_MAX_RETRY", "1")
    for name, value in (
        ("SSL_CERT_FILE", "worker.pem"),
        ("CURL_CA_BUNDLE", "curl.pem"),
        ("AWS_CA_BUNDLE", "aws.pem"),
    ):
        monkeypatch.setenv(name, value)
        assert object_store._read_client() == (value, "4", "7", "1")
        assert os.environ["GDAL_CURL_CA_BUNDLE"] == "rasterio.pem"


def test_corrupt_content_is_a_failed_image_only_and_recovers(store):
    data = store.data
    store.data = b"bad"
    with pytest.raises(OSError) as exc:
        pixel(store.uri)
    assert not isinstance(exc.value, object_store.StoreUnavailable)
    store.data, store.etag = data, '"v2"'
    assert pixel(store.uri) == 17


def test_head_error_does_not_keep_the_sdk_exception(store, monkeypatch, caplog):
    import traceback

    marker = "head-" + "private-marker"

    def refused(**kwargs):
        raise TimeoutError(marker)

    monkeypatch.setattr(object_store._read_client(), "head_object", refused)
    with caplog.at_level("DEBUG"), pytest.raises(object_store.StoreUnavailable) as caught:
        pixel(store.uri)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert marker not in "".join(traceback.format_exception(caught.value))
    assert marker not in caplog.text
    assert not store.reads


@pytest.mark.parametrize("fallback", [False, True])
def test_upload_diagnostics_never_relay_request_or_response_data(
    store, monkeypatch, caplog, fallback
):
    import traceback

    marker = "upload-" + "private-marker"
    path = f"/tmp/{marker}.tif"
    key = f"fields/{marker}.tif"

    def denied(*args, **kwargs):
        raise OSError(marker)

    broken = SimpleNamespace(head_bucket=denied, create_bucket=denied, upload_file=denied)
    monkeypatch.setattr(object_store, "_client", lambda: broken)
    monkeypatch.setattr(object_store, "S3_ALLOW_FILE_FALLBACK", str(fallback))
    with caplog.at_level("DEBUG"):
        if fallback:
            assert object_store.upload_cog(path, key) == f"file://{path}"
        else:
            with pytest.raises(
                object_store.ObjectStoreUploadError, match="S3 upload failed"
            ) as caught:
                object_store.upload_cog(path, key)
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert marker not in "".join(traceback.format_exception(caught.value))
    assert marker not in caplog.text
    assert "create_bucket" in caplog.text and "S3 upload failed" in caplog.text


@pytest.mark.parametrize("stage,status", [("head", 404), ("get", 404), ("get", 412), ("get", 416)])
def test_only_missing_initial_object_can_trigger_display_lookup(store, stage, status):
    setattr(store, stage, status)
    with pytest.raises(OSError) as exc:
        pixel(store.uri)
    assert isinstance(exc.value, object_store.ImageMissing) == (stage == "head" and status == 404)


def test_first_readers_together_build_one_client(store, monkeypatch):
    boto3 = pytest.importorskip("boto3")
    object_store._image_client.cache_clear()
    built, together = [], threading.Barrier(8)
    real = boto3.session.Session

    def session(*args, **kwargs):
        built.append(1)
        return real(*args, **kwargs)

    def read(_):
        together.wait(10)
        return object_store._read_client()

    monkeypatch.setattr(boto3.session, "Session", session)
    with ThreadPoolExecutor(8) as pool:
        clients = list(pool.map(read, range(8)))
    assert len(built) == 1
    assert all(client is clients[0] for client in clients)


@pytest.mark.parametrize("limit", ["0", "7"])
def test_client_accepts_what_gdal_accepts(store, monkeypatch, limit):
    """GDAL takes 0 as no limit and a decimal count; the client must not refuse every read."""
    pytest.importorskip("boto3")
    object_store._image_client.cache_clear()
    for name in ("GDAL_HTTP_CONNECTTIMEOUT", "GDAL_HTTP_TIMEOUT"):
        monkeypatch.setenv(name, limit)
    monkeypatch.setenv("GDAL_HTTP_MAX_RETRY", "3.0")
    config = object_store._read_client().meta.config
    assert (config.connect_timeout, config.read_timeout) == ((None,) if limit == "0" else (7,)) * 2


@pytest.mark.parametrize("answers", [True, False])
def test_the_bucket_check_refuses_when_the_store_does(monkeypatch, answers):
    class Client:
        def head_bucket(self, Bucket):
            assert Bucket == "fields"
            if not answers:
                raise RuntimeError("private store text")

    monkeypatch.setattr(object_store, "_read_client", Client)
    if answers:
        return object_store.require_image_bucket("s3://fields/a.tif")
    with pytest.raises(object_store.StoreUnavailable) as exc:
        object_store.require_image_bucket("s3://fields/a.tif")
    assert "private" not in str(exc.value)
    assert exc.value.__cause__ is None


@pytest.mark.parametrize("reader", ["grid", "batch"])
def test_an_outage_is_not_called_a_damaged_image(store, reader):
    """A damaged image is named and passed over; a silent store says nothing about the image."""
    import layer_lookup
    import ndvi_batch

    layer = {"field_id": "f", "cog_url": store.uri, "acquisition_date": "2026-01-03"}
    layer["_report_cog_io_failure"] = True

    def read():
        if reader == "grid":
            return layer_lookup.grid_from_cog(layer, "ndvi", "2026-01-03", 4, object_store)
        return ndvi_batch.read_stats(layer, "ndvi", "2026-01-03", 4)

    store.head = 503
    with pytest.raises(object_store.StoreUnavailable):
        read()
    store.head = 404
    with pytest.raises(layer_lookup.CogReadFailure):
        read()


@pytest.mark.parametrize("kind", ["pipe", "directory"])
def test_what_is_not_a_file_is_refused_before_gdal(tmp_path, monkeypatch, kind):
    path = tmp_path / "field.tif"
    os.mkfifo(path) if kind == "pipe" else path.mkdir()
    monkeypatch.setattr(rasterio, "open", lambda *a, **k: pytest.fail("reached GDAL"))
    for name in (path, f"file://{path}"):
        with pytest.raises(OSError, match="not a file"), object_store.open_image(name):
            pass
    with pytest.raises(HTTPException) as refused:
        safe_raster_source(f"file://{path}", str(tmp_path), set())
    assert refused.value.status_code == 400
    assert not object_store.exists_locally(str(path))
    assert not object_store.exists_locally(f"file://{path}")


def test_gdal_takes_the_operators_certificates(tmp_path, monkeypatch):
    first, second = tmp_path / "curl.pem", tmp_path / "ssl.pem"
    empty = tmp_path / "empty.pem"
    first.write_text("curl")
    second.write_text("ssl")
    empty.touch()
    for curl, ssl, named, used in (
        (first, second, None, first),
        ("", second, None, second),
        (tmp_path / "gone.pem", second, None, second),
        (empty, second, None, second),
        (first, second, "explicit.pem", "explicit.pem"),
        ("", tmp_path / "gone.pem", None, None),
    ):
        monkeypatch.setenv("CURL_CA_BUNDLE", str(curl))
        monkeypatch.setenv("SSL_CERT_FILE", str(ssl))
        monkeypatch.delenv("GDAL_CURL_CA_BUNDLE", raising=False)
        if named:
            monkeypatch.setenv("GDAL_CURL_CA_BUNDLE", named)
        object_store.gdal_http_defaults()
        assert os.environ.get("GDAL_CURL_CA_BUNDLE") == (str(used) if used else None)


def test_the_started_service_uses_the_operators_certificates():
    """Rasterio names its own bundle on import, so the service has to name the operator's first."""
    here = os.path.dirname(os.path.abspath(__file__))
    env = {k: v for k, v in os.environ.items() if not k.endswith("CA_BUNDLE")}
    env |= {"SSL_CERT_FILE": os.path.abspath(__file__), "PYTHONPATH": os.pathsep.join(sys.path)}
    said = subprocess.run(
        [sys.executable, "-c", "import main, os; print(os.environ['GDAL_CURL_CA_BUNDLE'])"],
        cwd=here,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert said.stdout.splitlines()[-1:] == [env["SSL_CERT_FILE"]], said.stderr[-2000:]


async def test_the_file_check_opens_the_files_of_the_service_alone(tmp_path, monkeypatch):
    from routers import analysis

    folder = tmp_path / "rasters"
    folder.mkdir()
    (folder / "a.tif").write_bytes(image(17))
    (tmp_path / "outside.tif").write_bytes(image(17))
    os.mkfifo(folder / "pipe.tif")
    monkeypatch.setattr(analysis, "UPLOAD_DIR", str(folder))
    monkeypatch.setattr(analysis, "AGENT_TOKEN", "service")

    async def check(path):
        return await analysis.cog_validate(str(path), x_agent_token="service")

    assert (await check(folder / "a.tif"))["tiled"] is True
    assert (await check(folder / "gone.tif"))["valid"] is False

    import cog_writer

    reader = []
    monkeypatch.setattr(cog_writer, "validate_cog", lambda _: reader.append(threading.get_ident()))
    await check(folder / "a.tif")
    assert reader and reader != [threading.get_ident()], "the file was read on the event loop"
    for path in (tmp_path / "outside.tif", folder / "../outside.tif", folder / "pipe.tif", "/etc"):
        with pytest.raises(HTTPException) as refused:
            await check(path)
        assert refused.value.status_code == 400


@pytest.mark.parametrize("path", ["direct", "backfill"])
def test_two_downloads_never_share_a_file(tmp_path, monkeypatch, path):
    """The two identifiers differ after their first eight digits only: a shortened name collides."""
    import cdse_client
    import imagery_source_gate
    import raster_backfill_scene_processing as backfill
    import raster_cdse_processing as direct
    from raster_api_models import ProcessCdseRequest
    from raster_runtime_state import JOBS

    module = direct if path == "direct" else backfill
    names = iter(uuid.UUID(int=(0xABCD1234 << 96) + n) for n in (1, 2))
    monkeypatch.setattr(module, "uuid", SimpleNamespace(uuid4=lambda: next(names)))
    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: False)
    monkeypatch.setattr(cdse_client, "is_configured", lambda: True)
    sent = iter((b"first", b"second"))
    monkeypatch.setattr(
        cdse_client, "get_client", lambda: SimpleNamespace(process_index=lambda **_: next(sent))
    )
    written = []

    def process(job, request):
        written.append(request.raster_url)
        JOBS.set(job, {"status": "completed", "result": {"layer_id": job, "persisted": True}})

    ctx = SimpleNamespace(
        _jobs=JOBS,
        JobStatus=SimpleNamespace(
            pending="pending", processing="processing", completed="completed", failed="failed"
        ),
        UPLOAD_DIR=str(tmp_path),
        ProcessRequest=lambda **kw: SimpleNamespace(**kw),
        IndicatorKind=str,
        SourceFormat=SimpleNamespace(sentinel2_l2a="sentinel2_l2a"),
        BandMapping=lambda: None,
        _run_processing=process,
        logger=logging.getLogger("download-names"),
    )
    bbox = [44, 15, 44.001, 15.001]
    for job in ("names-1", "names-2"):
        if path == "direct":
            request = ProcessCdseRequest(
                tenant_id="t", bbox=bbox, indicators=["ndvi"], date_from="2026-10-01"
            )
            direct.run_cdse_processing(ctx, job, "field-1", request)
        else:
            scene = {"item_id": "s", "datetime": "2026-10-01T07:00:00Z", "bbox": bbox}
            backfill.process_backfill_scene_cdse(ctx, scene, "ndvi", "f", "t", None, None, job)
    assert [open(name, "rb").read() for name in written] == [b"first", b"second"]
