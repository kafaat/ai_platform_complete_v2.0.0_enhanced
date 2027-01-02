"""Pin a remote read to one revision, then reload the same key on the next open."""

import io
from unittest.mock import Mock

import object_store
import pytest


def image(value, size=2):
    import numpy as np
    from rasterio.io import MemoryFile
    from rasterio.transform import from_origin

    with MemoryFile() as mem:
        with mem.open(
            driver="GTiff",
            width=size,
            height=size,
            count=1,
            dtype="float32",
            transform=from_origin(10, 20, 1, 1),
        ) as dataset:
            dataset.write(np.full((size, size), value, dtype="float32"), 1)
        return mem.read()


@pytest.mark.unit
@pytest.mark.parametrize("changed", [False, True])
def test_remote_revision(monkeypatch, changed):
    versions = {'"one"': image(0.25), '"two"': image(0.75)}
    client = Mock()
    client.head_object.side_effect = [
        {"ETag": tag, "ContentLength": len(data)} for tag, data in versions.items()
    ]

    def fetch(Bucket, Key, IfMatch, Range):
        tag = '"two"' if changed else IfMatch
        data = versions[tag]
        start, end = map(int, Range.removeprefix("bytes=").split("-"))
        return {
            "ETag": tag,
            "ContentRange": f"bytes {start}-{end}/{len(data)}",
            "ContentLength": end - start + 1,
            "Body": io.BytesIO(data[start : end + 1]),
        }

    client.get_object.side_effect = fetch
    monkeypatch.setattr(object_store, "_read_client", lambda: client)

    def read():
        with object_store.open_image("s3://farm/scene.tif") as src:
            return src.read(1).mean()

    if changed:
        with pytest.raises(OSError, match="image version or range changed"):
            read()
    else:
        assert read() == 0.25
    assert client.get_object.call_args.kwargs["IfMatch"] == '"one"'
    assert read() == 0.75
    assert client.get_object.call_args.kwargs["IfMatch"] == '"two"'


@pytest.mark.integration
@pytest.mark.parametrize(
    "replacement", ["between_opens", "precondition_failed", "ignored_if_match"]
)
@pytest.mark.parametrize("sdk", [False, True])
def test_remote_revision_over_http(monkeypatch, replacement, sdk):
    """Real GDAL, multiple loopback ranges; test both the stub and the actual S3 client."""
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    import numpy as np

    # Larger than the 128 KiB reader buffer, forcing a second range on the same open.
    versions = {'"one"': image(0.25, 512), '"two"': image(0.75, 512)}
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            calls.append(("HEAD", self.path, self.server.tag))
            self.send_response(200)
            self.send_header("ETag", self.server.tag)
            self.send_header("Content-Length", str(len(versions[self.server.tag])))
            self.end_headers()

        def do_GET(self):
            tag = self.server.tag
            condition = self.headers.get("If-Match")
            calls.append(("GET", self.path, condition))
            if condition != tag and replacement != "ignored_if_match":
                self.send_error(412)
                return
            data = versions[tag]
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            if replacement != "between_opens":
                self.server.tag = '"two"'
            self.send_response(206)
            self.send_header("ETag", tag)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            self.wfile.write(data[start : end + 1])

    class LoopbackClient:
        def request(self, method, path, headers):
            conn = HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request(method, path, headers=headers)
                with conn.getresponse() as response:
                    if response.status == 412:
                        error = OSError("precondition failed")
                        error.response = {"ResponseMetadata": {"HTTPStatusCode": 412}}
                        raise error
                    return {
                        "ETag": response.getheader("ETag"),
                        "ContentLength": int(response.getheader("Content-Length")),
                        "ContentRange": response.getheader("Content-Range"),
                        "Body": io.BytesIO(response.read()),
                    }
            finally:
                conn.close()

        def head_object(self, Bucket, Key):
            return self.request("HEAD", f"/{Bucket}/{Key}", {})

        def get_object(self, Bucket, Key, IfMatch, Range):
            return self.request("GET", f"/{Bucket}/{Key}", {"If-Match": IfMatch, "Range": Range})

    def read(expected):
        with object_store.open_image("/vsis3/farm/scene.tif") as src:
            np.testing.assert_array_equal(src.read(1), expected)

    monkeypatch.setattr(object_store, "_read_client", LoopbackClient)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        if sdk:
            pytest.importorskip("boto3")
            client = object_store._image_client(
                f"http://127.0.0.1:{server.server_port}",
                "us-east-1",
                "loopback",
                "fixture",
                True,
                3,
                5,
                0,
            )
            monkeypatch.setattr(object_store, "_read_client", lambda: client)
        server.tag = '"one"'
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            if replacement == "between_opens":
                read(0.25)
                server.tag = '"two"'
            else:
                message = (
                    "image missing or changed"
                    if replacement == "precondition_failed"
                    else "image version or range changed"
                )
                with pytest.raises(OSError, match=message):
                    read(0.25)
            assert len(calls) >= 3
            assert calls[0] == ("HEAD", "/farm/scene.tif", '"one"')
            assert set(calls[1:]) == {("GET", "/farm/scene.tif", '"one"')}
            calls.clear()
            read(0.75)
            assert calls[0] == ("HEAD", "/farm/scene.tif", '"two"')
            assert set(calls[1:]) == {("GET", "/farm/scene.tif", '"two"')}
        finally:
            server.shutdown()
            thread.join(timeout=5)
            if sdk:
                client.close()
                object_store._image_client.cache_clear()
