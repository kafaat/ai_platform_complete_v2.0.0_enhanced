import asyncio
import json
import socket
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit


@pytest.fixture
def main(monkeypatch):
    from tests_v9.service_module import load_service_main

    monkeypatch.syspath_prepend(str(ROOT / "services/video-processor"))
    # Other modules (test_roadmap_phase23) leave an httpx stub in sys.modules; the service
    # must import the real client these tests mock with MockTransport.
    monkeypatch.setitem(sys.modules, "httpx", httpx)
    for name in ("main", "router_registry", "routers", "routers.streams", "routers.health"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = load_service_main(
        str(ROOT / "services/video-processor"), required_attrs=("process_stream_loop",)
    )
    known = {"camera.invalid": "192.168.1.20"}
    monkeypatch.setattr(
        module.socket,
        "getaddrinfo",
        lambda host, *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (known[host], 0))],
    )
    module.known_addresses = known
    yield module
    for name in ("main", "router_registry", "routers", "routers.streams", "routers.health"):
        sys.modules.pop(name, None)


@pytest.mark.parametrize(
    "usb,http,expected",
    [
        (0, None, 0),
        (2, None, 2),
        (None, "https://camera.invalid/live", "https://camera.invalid/live"),
    ],
)
def test_capture_preserves_device_index(main, monkeypatch, usb, http, expected):
    seen = []

    async def capture(source):
        seen.append(source)
        raise asyncio.CancelledError()

    monkeypatch.setattr(main, "async_capture", capture)
    state = main.StreamState(main.StreamConfig(stream_id="test", usb_index=usb, http_url=http))
    monkeypatch.setattr(main, "STREAMS", {"test": state})
    asyncio.run(main.process_stream_loop("test"))
    assert seen == [expected]


@pytest.mark.parametrize("name", ["http_url", "rtsp_url"])
def test_a_camera_name_that_now_leads_inside_is_not_opened(main, monkeypatch, name):
    """The address is asked again before each opening, not only when the stream is registered."""
    seen = []

    async def capture(source):
        seen.append(source)
        main.known_addresses["camera.invalid"] = "169.254.169.254"

    async def no_wait(seconds):
        return None

    async def no_proxy(*_args):
        return None

    monkeypatch.setattr(main, "async_capture", capture)
    monkeypatch.setattr(main, "_open_zlm_proxy", no_proxy)
    monkeypatch.setattr(main.asyncio, "sleep", no_wait)
    url = "rtsp://camera.invalid/live" if name == "rtsp_url" else "http://camera.invalid/live"
    state = main.StreamState(main.StreamConfig(stream_id="test", **{name: url}))
    monkeypatch.setattr(main, "STREAMS", {"test": state})
    asyncio.run(main.process_stream_loop("test"))
    assert seen == [url]
    assert (state.status, state.error_count) == ("error", 11)


def test_our_own_media_server_is_not_asked_about(main, monkeypatch):
    """Its address is internal by design: only what a user typed is judged."""
    seen = []

    async def capture(source):
        seen.append(source)
        raise asyncio.CancelledError()

    async def proxied(*_args):
        return "key"

    def judged(source):
        raise AssertionError(source)

    monkeypatch.setattr(main, "async_capture", capture)
    monkeypatch.setattr(main, "_open_zlm_proxy", proxied)
    monkeypatch.setattr(main, "ZLMEDIA_API_URL", "http://127.0.0.1:8080")
    url = "rtsp://camera.invalid/live"
    state = main.StreamState(main.StreamConfig(stream_id="test", rtsp_url=url))
    monkeypatch.setattr(main, "_source_still_allowed", judged)
    monkeypatch.setattr(
        main.asyncio, "sleep", lambda _s: (_ for _ in ()).throw(asyncio.CancelledError())
    )
    monkeypatch.setattr(main, "STREAMS", {"test": state})
    asyncio.run(main.process_stream_loop("test"))
    assert seen == ["http://127.0.0.1:8080/live/test.live.flv"]


@pytest.mark.parametrize(
    "code,expected",
    [(-1, "rtsp://camera.invalid/live"), (0, "http://zlm.invalid/live/test.live.flv")],
)
def test_proxy_application_result(main, monkeypatch, code, expected):
    seen = []

    async def capture(source):
        seen.append(source)
        raise asyncio.CancelledError()

    monkeypatch.setattr(main, "async_capture", capture)
    monkeypatch.setattr(main, "ZLMEDIA_API_URL", "http://zlm.invalid")
    original = httpx.AsyncClient

    class MockClient(original):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(
                lambda req: httpx.Response(200, json={"code": code, "msg": "test"})
            )
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    state = main.StreamState(
        main.StreamConfig(stream_id="test", rtsp_url="rtsp://camera.invalid/live")
    )
    monkeypatch.setattr(main, "STREAMS", {"test": state})
    asyncio.run(main.process_stream_loop("test"))
    assert seen == [expected]


# ── VIDEO-02: HTTP 200 مع code ≠ 0 رفضٌ في كلّ العميل لا نجاح ─────────────────
class _Resp:
    def __init__(self, payload, status_code=200, content_type=None, content=b""):
        self.status_code = status_code
        self._payload = payload
        self.headers = {"content-type": content_type} if content_type else {}
        self.content = content
        self.text = "body"

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _zlm(main, resp):
    import zlmedia_client

    return zlmedia_client.ZLMediaKitClient(
        base_url="http://zlm.invalid", secret="s", request_fn=lambda url, params: resp
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.start_record("s1"),
        lambda c: c.stop_record("s1"),
        lambda c: c.add_stream_proxy("s1", "rtsp://camera.invalid/live"),
        lambda c: c.del_stream_proxy("__defaultVhost__/live/s1"),
        lambda c: c.get_media_list(),
    ],
)
@pytest.mark.parametrize("code", [-1, -100, -300, True])
def test_client_http_200_with_nonzero_code_is_failure(main, call, code):
    out = call(_zlm(main, _Resp({"code": code, "msg": "can not find the stream"})))
    assert out["ok"] is False
    assert out["code"] == code
    assert out["error"] == "zlmediakit_rejected"


def test_client_http_200_non_json_is_failure(main):
    out = _zlm(main, _Resp(ValueError("html"))).start_record("s1")
    assert out["ok"] is False and out["code"] is None


def test_client_code_zero_is_success(main):
    out = _zlm(main, _Resp({"code": 0, "result": True})).start_record("s1")
    assert out["ok"] is True and out["code"] == 0 and "error" not in out


def test_client_snapshot_json_rejection_is_failure(main):
    resp = _Resp({"code": -100, "msg": "secret wrong"}, content_type="application/json")
    out = _zlm(main, resp).snapshot("s1")
    assert out["ok"] is False and out["code"] == -100 and out["content"] == b""


@pytest.mark.parametrize("route", ["record_start", "record_stop"])
def test_record_rejection_emits_no_recording_event(main, monkeypatch, route):
    import routers.streams as streams

    events = []

    async def emit(event):
        events.append(event["kind"] if isinstance(event, dict) and "kind" in event else event)

    monkeypatch.setattr(streams, "emit_stream_event", emit)
    monkeypatch.setattr(streams, "_client", lambda: _zlm(main, _Resp({"code": -1, "msg": "x"})))
    streams.registry.register(
        stream_id="rec1", tenant_id="t1", source_url="usb:0", created_at="2026-11-11T00:00:00Z"
    )
    try:
        body = asyncio.run(getattr(streams, route)("rec1", user={"tenant_id": "t1"}))
    finally:
        streams.registry.remove("rec1")
    assert body["ok"] is False and body["state"] == "error"
    assert not any("recording." in str(e) for e in events), events


@pytest.mark.parametrize(
    "status,payload,ok",
    [(200, {"code": 0}, True), (200, {"code": -100}, False), (401, {"code": 0}, False)],
)
def test_readyz_requires_code_zero(main, monkeypatch, status, payload, ok):
    original = httpx.AsyncClient

    def handler(req):
        if "zlm.invalid" in str(req.url):
            return httpx.Response(status, json=payload)
        return httpx.Response(200, json={})

    class MockClient(original):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    monkeypatch.setattr(main, "ZLMEDIA_API_URL", "http://zlm.invalid")
    deps = asyncio.run(main.check_video_dependencies())
    assert deps["zlmediakit"]["ok"] is ok


# ── إعادة تشغيل المعرّف نفسه: الوكيل يُزال عند الإيقاف، و«already exists» لا يُعاد استخدامه
#    كما هو (قد يسحب مصدراً آخر) بل يُزال ويُعاد إنشاؤه بعنوان هذا البثّ ──
def _run_loop_with_proxy_reply(main, monkeypatch, payload, *, replies=None):
    seen, calls = [], []

    async def capture(source):
        seen.append(source)
        raise asyncio.CancelledError()

    monkeypatch.setattr(main, "async_capture", capture)
    monkeypatch.setattr(main, "ZLMEDIA_API_URL", "http://zlm.invalid")
    original = httpx.AsyncClient
    queue = list(replies) if replies is not None else None

    def handler(req):
        calls.append((req.url.path, json.loads(req.content or b"{}")))
        if queue is not None:
            return httpx.Response(200, json=queue.pop(0))
        return httpx.Response(200, json=payload)

    class MockClient(original):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    state = main.StreamState(
        main.StreamConfig(stream_id="test", rtsp_url="rtsp://camera.invalid/live")
    )
    monkeypatch.setattr(main, "STREAMS", {"test": state})
    asyncio.run(main.process_stream_loop("test"))
    return seen, state, calls


_EXISTS = {"code": -1, "msg": "This stream already exists"}


def test_orphan_proxy_is_replaced_with_this_streams_source(main, monkeypatch):
    seen, state, calls = _run_loop_with_proxy_reply(
        main,
        monkeypatch,
        None,
        replies=[_EXISTS, {"code": 0}, {"code": 0, "data": {"key": "__defaultVhost__/live/test"}}],
    )
    paths = [c[0] for c in calls]
    assert paths == [
        "/index/api/addStreamProxy",
        "/index/api/delStreamProxy",
        "/index/api/addStreamProxy",
    ]
    assert calls[1][1]["key"] == "__defaultVhost__/live/test"
    # The re-created proxy pulls THIS stream's camera, never the orphan's source.
    assert calls[2][1]["url"] == "rtsp://camera.invalid/live"
    assert seen == ["http://zlm.invalid/live/test.live.flv"]
    assert state.zlm_proxy_key == "__defaultVhost__/live/test"


def test_existing_proxy_is_not_reused_when_it_cannot_be_replaced(main, monkeypatch):
    seen, state, calls = _run_loop_with_proxy_reply(
        main, monkeypatch, None, replies=[_EXISTS, {"code": -1, "msg": "no such proxy"}]
    )
    assert [c[0] for c in calls] == ["/index/api/addStreamProxy", "/index/api/delStreamProxy"]
    assert seen == ["rtsp://camera.invalid/live"]
    assert state.zlm_proxy_key is None


def test_existing_proxy_that_reappears_is_not_reused(main, monkeypatch):
    seen, state, _calls = _run_loop_with_proxy_reply(
        main, monkeypatch, None, replies=[_EXISTS, {"code": 0}, _EXISTS]
    )
    assert seen == ["rtsp://camera.invalid/live"]
    assert state.zlm_proxy_key is None


def test_created_proxy_key_is_recorded(main, monkeypatch):
    _seen, state, _calls = _run_loop_with_proxy_reply(
        main, monkeypatch, {"code": 0, "data": {"key": "__defaultVhost__/live/test"}}
    )
    assert state.zlm_proxy_key == "__defaultVhost__/live/test"


_KEY = "__defaultVhost__/live/test"


def _dead_camera(main, monkeypatch, delete):
    """A stream behind a proxy whose camera never answers; ``delete`` is the media server."""
    seen = []

    class FakeClient:
        def __init__(self, base_url="", secret=""):
            seen.append((base_url, secret))

        def del_stream_proxy(self, key):
            return {"ok": delete(key, state)}

    async def no_frame(source):
        return None

    async def opened(client, stream_id, url):
        return _KEY

    real_sleep = asyncio.sleep

    async def no_wait(seconds):
        await real_sleep(0)

    async def emit(event):
        return None

    import routers.streams as streams

    monkeypatch.setattr(streams, "_client", FakeClient)
    monkeypatch.setattr(streams, "emit_stream_event", emit)
    monkeypatch.setattr(main, "ZLMediaKitClient", FakeClient)
    monkeypatch.setattr(main, "ZLMEDIA_API_URL", "http://zlm.invalid")
    monkeypatch.setattr(main, "ZLMEDIAKIT_API_SECRET", "s3cret")
    monkeypatch.setattr(main, "_open_zlm_proxy", opened)
    monkeypatch.setattr(main, "async_capture", no_frame)
    monkeypatch.setattr(main.asyncio, "sleep", no_wait)
    state = main.StreamState(
        main.StreamConfig(
            stream_id="test", rtsp_url="rtsp://camera.invalid/live", tenant_id="tenant_a"
        )
    )
    monkeypatch.setattr(main, "STREAMS", {"test": state})
    return streams, state, seen


def test_a_stream_that_gives_up_deletes_its_proxy(main, monkeypatch):
    """Nobody is left to end it: the failed stream may be dropped to make room."""
    calls = []

    def delete(key, state):
        calls.append((key, state.status))
        return True

    _streams, state, seen = _dead_camera(main, monkeypatch, delete)
    asyncio.run(main.process_stream_loop("test"))
    # Deleted once, while the stream still held its slot; then the slot is given up.
    assert calls == [(_KEY, "active")]
    assert seen == [("http://zlm.invalid", "s3cret")]
    assert state.status == "error" and not state.holds_slot


def test_a_refused_deletion_keeps_the_slot_and_the_stop_tries_again(main, monkeypatch):
    """The camera is still pulled: the key is the only way left to end that."""
    answers = [False, True]
    streams, state, _seen = _dead_camera(main, monkeypatch, lambda key, s: answers.pop(0))
    asyncio.run(main.process_stream_loop("test"))
    assert state.status == "error" and state.zlm_proxy_key == _KEY and state.holds_slot
    asyncio.run(streams.stop_stream("test", user={"tenant_id": "tenant_a"}))
    assert answers == [] and state.zlm_proxy_key is None


def test_a_stop_during_the_deletion_answers_after_it(main, monkeypatch):
    """Else the late deletion hits the proxy of a new stream with the same id."""
    import threading

    began, finish, order = threading.Event(), threading.Event(), []

    def delete(key, state):
        began.set()
        finish.wait(5)
        order.append("deleted")
        return True

    streams, state, _seen = _dead_camera(main, monkeypatch, delete)

    async def run():
        state.task = asyncio.create_task(main.process_stream_loop("test"))
        await asyncio.to_thread(began.wait, 5)
        stop = asyncio.create_task(streams.stop_stream("test", user={"tenant_id": "tenant_a"}))
        for _ in range(20):
            await asyncio.sleep(0)
        order.append("still waiting" if not stop.done() else "answered too early")
        with pytest.raises(main.HTTPException) as gone:
            await streams.stop_stream("test", user={"tenant_id": "tenant_a"})
        assert gone.value.status_code == 404
        with pytest.raises(main.HTTPException) as taken:
            await streams.create_stream(
                main.CreateStreamRequest(stream_id="test", usb_index=1),
                user={"tenant_id": "tenant_a"},
            )
        assert taken.value.status_code == 409
        finish.set()
        await stop
        order.append("answered")
        assert main.STREAMS == {}

    asyncio.run(run())
    assert order == ["still waiting", "deleted", "answered"]


def test_stop_stream_deletes_the_zlmediakit_proxy(main, monkeypatch):
    import routers.streams as streams

    deleted = []

    class FakeClient:
        def del_stream_proxy(self, key):
            deleted.append(key)
            return {"ok": True}

    async def emit(event):
        return None

    monkeypatch.setattr(streams, "_client", FakeClient)
    monkeypatch.setattr(streams, "emit_stream_event", emit)
    state = main.StreamState(
        main.StreamConfig(stream_id="p1", rtsp_url="rtsp://camera.invalid/live", tenant_id="t1")
    )
    state.zlm_proxy_key = "__defaultVhost__/live/p1"
    state.task = type("Capture", (), {"cancel": lambda self: deleted.append("cancelled")})()
    monkeypatch.setattr(main, "STREAMS", {"p1": state})

    async def cut_short(client):
        raise asyncio.CancelledError

    with monkeypatch.context() as cut:
        cut.setattr(state, "close_proxy", cut_short)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(streams.stop_stream("p1", user={"tenant_id": "t1"}))
    assert main.STREAMS == {"p1": state} and deleted == ["cancelled"]
    asyncio.run(streams.stop_stream("p1", user={"tenant_id": "t1"}))
    assert deleted == ["cancelled", "cancelled", "__defaultVhost__/live/p1"]


# ── usb_index محصور في فهرس جهازٍ صرف (لا اختيار خلفيّة OpenCV ولا «أيّ كاميرا») ──
@pytest.mark.parametrize("value", [-1, 64, 100, 200, 1900])
def test_usb_index_outside_device_range_rejected(main, value):
    from pydantic import ValidationError

    for model in (main.CreateStreamRequest, main.StreamConfig):
        with pytest.raises(ValidationError):
            model(stream_id="u", usb_index=value)


@pytest.mark.parametrize("value", [0, 63])
def test_usb_index_device_range_accepted(main, value):
    assert main.CreateStreamRequest(usb_index=value).usb_index == value


def test_create_stream_out_of_range_usb_index_is_422(main):
    from fastapi.testclient import TestClient

    main.app.dependency_overrides[main._get_current_user] = lambda: {"tenant_id": "t1"}
    try:
        response = TestClient(main.app).post("/v1/streams", json={"usb_index": 100})
    finally:
        main.app.dependency_overrides.clear()
    assert response.status_code == 422, response.text
    assert not main.STREAMS
