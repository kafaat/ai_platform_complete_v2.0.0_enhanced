"""A stream id can be given to another camera: what was asked of the first stays with the first.

Also what a stream says about itself: the time of its frame, of its events, its source and its
model (VIDEO-LATE-ANSWER-HITS-THE-NEXT-STREAM-01).
"""

from __future__ import annotations

import asyncio
import gc
import itertools
import sys
import threading
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pytest

pytestmark = pytest.mark.unit

VIDEO = Path(__file__).resolve().parents[1] / "services" / "video-processor"
MODULES = ("main", "router_registry", "routers", "routers.streams", "routers.health")
OWNER = {"tenant_id": "tenant_a", "role": "user"}
OTHER = {"tenant_id": "tenant_b", "role": "user"}
FRAME = np.zeros((4, 4, 3), dtype=np.uint8)


@pytest.fixture
def vp(monkeypatch):
    from tests_v9.service_module import load_service_main

    monkeypatch.syspath_prepend(str(VIDEO))
    monkeypatch.setitem(sys.modules, "httpx", httpx)
    cv2 = types.ModuleType("cv2")
    cv2.imencode = lambda ext, frame: (True, np.frombuffer(b"\xff\xd8jpeg", dtype=np.uint8))
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    for name in MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = load_service_main(str(VIDEO), required_attrs=("STREAMS", "process_stream_loop"))

    async def idle(stream_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(module, "process_stream_loop", idle)
    module.events = []

    async def emit(event):
        module.events.append(event)

    monkeypatch.setattr(sys.modules["routers.streams"], "emit_stream_event", emit)
    yield module
    for name in MODULES:
        sys.modules.pop(name, None)


class MediaServer:
    """Records what it is told; the first command waits until ``answer`` is set."""

    def __init__(self, reply):
        self.reply, self.calls = reply, []
        self.asked, self.answer = threading.Event(), threading.Event()

    def _command(self, name, stream_id):
        self.calls.append((name, stream_id))
        if len(self.calls) == 1:
            self.asked.set()
            assert self.answer.wait(5)
            return self.reply
        return {"ok": True, "status_code": 200}

    def start_record(self, stream_id):
        return self._command("start", stream_id)

    def stop_record(self, stream_id):
        return self._command("stop", stream_id)

    def snapshot(self, stream_id, *, picture_key):
        return self._command("snapshot", stream_id)


async def _create(vp, usb, user=OWNER):
    await vp.create_stream(vp.CreateStreamRequest(stream_id="cam", usb_index=usb), user=user)


async def _status(call):
    from fastapi import HTTPException

    try:
        return 200, await call
    except HTTPException as exc:
        return exc.status_code, exc.detail


OK = {"ok": True, "status_code": 200, "content": b"IMG"}
REJECTED = {"ok": False, "status_code": 200, "error": "zlmediakit_rejected"}
NO_ANSWER = {"ok": False, "error": "ReadTimeout"}


def _late(vp, monkeypatch, route, reply, *, again=None, meanwhile=None):
    """Ask ``route`` of camera 1, end that stream, maybe give its id to camera 2, then answer."""
    server = MediaServer(reply)
    streams = sys.modules["routers.streams"]
    monkeypatch.setattr(streams, "_client", lambda: server)

    async def run():
        await _create(vp, 1)
        pending = asyncio.create_task(_status(getattr(vp, route)("cam", user=OWNER)))
        assert await asyncio.to_thread(server.asked.wait, 5)
        await vp.stop_stream("cam", user=OWNER)
        if again is not None:
            await _create(vp, 2, user=again)
        extra = asyncio.create_task(meanwhile()) if meanwhile else None
        for _ in range(20):
            await asyncio.sleep(0)
        vp.events.append("answered")
        server.answer.set()
        answer = await pending
        return answer, (await extra if extra else None)

    answer, extra = asyncio.run(run())
    late = vp.events[vp.events.index("answered") + 1 :]
    return server, streams.registry.get("cam"), late, answer, extra


@pytest.mark.parametrize("reply", [OK, REJECTED, NO_ANSWER], ids=["ok", "rejected", "no-answer"])
@pytest.mark.parametrize("route", ["record_start", "record_stop"])
@pytest.mark.parametrize("again", [OWNER, {"tenant_id": "tenant_b"}, None])
def test_a_late_answer_changes_nothing_on_the_next_stream(vp, monkeypatch, route, reply, again):
    _server, entry, late, answer, _ = _late(vp, monkeypatch, route, reply, again=again)
    # Another tenant may hold the id now: the answer must not tell that apart from "gone".
    assert answer == (404, "Stream not found")
    assert late == []
    if again is None:
        assert entry is None
    else:
        assert (entry.source_url, entry.state, entry.last_event) == (
            "usb:2",
            "pending",
            "stream.started",
        )


@pytest.mark.parametrize(
    ("route", "reply", "commands"),
    [
        ("record_start", OK, ["start", "stop"]),
        ("record_start", NO_ANSWER, ["start", "stop"]),  # it may have started all the same
        ("record_start", REJECTED, ["start"]),
        ("record_stop", OK, ["stop"]),
    ],
)
def test_a_recording_nobody_asked_for_is_ended(vp, monkeypatch, route, reply, commands):
    """The media server knows the id alone: the late start may record the new camera."""
    server, _entry, _late_events, _answer, _ = _late(vp, monkeypatch, route, reply, again=OWNER)
    assert server.calls == [(name, "cam") for name in commands]


def test_the_new_streams_own_recording_survives_the_old_answer(vp, monkeypatch):
    """Its command waits for the old one to be settled, so the clean-up cannot end it."""
    server, entry, late, answer, extra = _late(
        vp,
        monkeypatch,
        "record_start",
        OK,
        again=OWNER,
        meanwhile=lambda: _status(vp.record_start("cam", user=OWNER)),
    )
    assert [name for name, _ in server.calls] == ["start", "stop", "start"]
    assert answer[0] == 404 and extra[0] == 200 and extra[1]["state"] == "recording"
    assert entry.state == "recording"
    assert [e["kind"] for e in late] == ["recording.started"]


def test_a_command_still_waiting_when_its_stream_ends_is_never_sent(vp, monkeypatch):
    server = MediaServer(OK)
    monkeypatch.setattr(sys.modules["routers.streams"], "_client", lambda: server)

    async def run():
        await _create(vp, 1)
        first = asyncio.create_task(_status(vp.record_stop("cam", user=OWNER)))
        assert await asyncio.to_thread(server.asked.wait, 5)
        second = asyncio.create_task(_status(vp.record_start("cam", user=OWNER)))
        for _ in range(20):
            await asyncio.sleep(0)
        await vp.stop_stream("cam", user=OWNER)
        await _create(vp, 2)
        server.answer.set()
        return (await first)[0], (await second)[0]

    assert asyncio.run(run()) == (404, 404)
    assert server.calls == [("stop", "cam")]


def test_an_unconfirmed_clean_up_is_logged(vp, monkeypatch):
    warned = []
    monkeypatch.setattr(vp.logger, "warning", lambda *a, **k: warned.append(a))
    monkeypatch.setattr(MediaServer, "stop_record", lambda self, stream_id: {"ok": False})
    _late(vp, monkeypatch, "record_start", OK)
    assert [args[1] for args in warned] == ["cam"]


@pytest.mark.parametrize("again", [{"tenant_id": "tenant_b"}, None])
def test_a_late_media_server_picture_is_not_handed_over(vp, monkeypatch, again):
    """It can show the camera of whoever holds the id now."""
    _s, _e, _l, answer, _ = _late(vp, monkeypatch, "snapshot_zlm", OK, again=again)
    assert answer == (404, "Stream not found")


class KeptPictures:
    """What ZLMediaKit's getSnap does with a kept picture: found by the URL's text, given back when
    a new capture fails, however old, and within the same second even at ``expire_sec=0``."""

    def __init__(self):
        self.kept, self.camera = {}, None

    def __call__(self, _url, params):
        import httpx

        if self.camera is not None:
            self.kept.setdefault(params["url"], self.camera)
        picture = self.kept.get(params["url"])
        if picture is None:
            return httpx.Response(
                200, content=b"PLACEHOLDER", headers={"content-type": "image/png"}
            )
        return httpx.Response(200, content=picture, headers={"content-type": "image/jpeg"})


@pytest.mark.parametrize("next_owner", [OWNER, OTHER])
@pytest.mark.parametrize("restarted", [False, True])
def test_the_picture_of_who_held_the_id_before_is_never_given(
    vp, monkeypatch, restarted, next_owner
):
    """Camera 2 cannot be captured: the media server then offers what it kept from camera 1."""
    server = KeptPictures()
    streams = sys.modules["routers.streams"]
    client = streams.ZLMediaKitClient
    monkeypatch.setattr(
        streams, "_client", lambda: client(base_url="http://zlm", secret="s", request_fn=server)
    )

    async def run():
        await _create(vp, 1)
        server.camera = b"CAMERA-1"
        first = await vp.snapshot_zlm("cam", user=OWNER)
        again = await vp.snapshot_zlm("cam", user=OWNER)
        await vp.stop_stream("cam", user=OWNER)
        if restarted:  # the pictures outlive the service, its generations do not
            streams.registry._generations = itertools.count(1)
        server.camera = None
        await _create(vp, 2, user=next_owner)
        return first.body, again.body, await vp.snapshot_zlm("cam", user=next_owner)

    first, again, second = asyncio.run(run())
    assert (first, again) == (b"CAMERA-1", b"CAMERA-1")
    assert second["snapshot"]["error"] == "zlmediakit_gave_no_picture"
    assert not second["snapshot"]["content"]
    assert len(server.kept) == 1


def test_two_streams_do_not_wait_for_each_other(vp, monkeypatch):
    server = MediaServer(OK)
    streams = sys.modules["routers.streams"]
    monkeypatch.setattr(streams, "_client", lambda: server)

    async def run():
        await _create(vp, 1)
        await vp.create_stream(vp.CreateStreamRequest(stream_id="b", usb_index=2), user=OWNER)
        first = asyncio.create_task(vp.record_start("cam", user=OWNER))
        assert await asyncio.to_thread(server.asked.wait, 5)
        other = await asyncio.wait_for(vp.record_start("b", user=OWNER), 5)
        assert not first.done()
        server.answer.set()
        return other, await first

    assert [r["state"] for r in asyncio.run(run())] == ["recording", "recording"]
    gc.collect()
    assert len(streams._record_locks) == 0  # nothing is kept for ids that are gone


def test_a_request_cut_short_still_settles_its_recording(vp, monkeypatch):
    """The media server had started it: the entry must say so, and one for an ended stream ends."""
    server = MediaServer(OK)
    streams = sys.modules["routers.streams"]
    monkeypatch.setattr(streams, "_client", lambda: server)

    async def run(end):
        server.calls.clear(), server.asked.clear(), server.answer.clear()
        await _create(vp, 1)
        asked = asyncio.create_task(vp.record_start("cam", user=OWNER))
        assert await asyncio.to_thread(server.asked.wait, 5)
        if end:
            await vp.stop_stream("cam", user=OWNER)
        asked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asked
        server.answer.set()
        async with asyncio.timeout(5):
            while len(streams._record_locks) and streams._record_locks["cam"].locked():
                await asyncio.sleep(0.01)
        entry = streams.registry.get("cam")
        if not end:
            await vp.stop_stream("cam", user=OWNER)
        return [name for name, _ in server.calls], entry and entry.state

    assert asyncio.run(run(False)) == (["start"], "recording")
    assert asyncio.run(run(True)) == (["start", "stop"], None)


def test_a_command_on_the_same_stream_still_answers(vp, monkeypatch):
    server = MediaServer(OK)
    server.answer.set()
    streams = sys.modules["routers.streams"]
    monkeypatch.setattr(streams, "_client", lambda: server)

    async def run():
        await _create(vp, 1)
        assert (await vp.record_start("cam", user=OWNER))["state"] == "recording"
        assert streams.registry.get("cam").state == "recording"
        return await vp.record_stop("cam", user=OWNER)

    assert asyncio.run(run())["state"] == "live"
    assert [c[0] for c in server.calls] == ["start", "stop"]


# ── every event carries its own time ──
def test_an_event_carries_the_time_it_happened(vp, monkeypatch):
    streams = sys.modules["routers.streams"]
    server = MediaServer(OK)
    server.answer.set()
    monkeypatch.setattr(streams, "_client", lambda: server)
    monkeypatch.setattr(vp, "MAX_CONCURRENT_STREAMS", 1)
    clock = [0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, 10, 0, clock[0], tzinfo=UTC)

    monkeypatch.setattr(streams, "datetime", Clock)

    async def run():
        await _create(vp, 1)
        clock[0] = 10
        await vp.record_start("cam", user=OWNER)
        clock[0] = 20
        await vp.record_stop("cam", user=OWNER)
        clock[0] = 30
        await vp.stop_stream("cam", user=OWNER)
        clock[0] = 40
        await _create(vp, 1)
        vp.STREAMS["cam"].status = "error"
        clock[0] = 50
        await vp.create_stream(vp.CreateStreamRequest(stream_id="b", usb_index=0), user=OWNER)

    asyncio.run(run())
    assert [(e["kind"], e["ts"][17:19]) for e in vp.events] == [
        ("stream.started", "00"),
        ("recording.started", "10"),
        ("recording.stopped", "20"),
        ("stream.stopped", "30"),
        ("stream.started", "40"),
        ("stream.stopped", "50"),  # the failed stream, dropped to make room
        ("stream.started", "50"),
    ]
    # And names the stream it is about: a late "stopped" of the first "cam" is not the second's.
    about = [(e["stream_created_at"][17:19], e["stream_generation"]) for e in vp.events]
    first, second, third = about[0], about[4], about[6]
    assert about == [first] * 4 + [second] * 2 + [third] and len({first, second, third}) == 3


# ── a frame says when it was captured, and an old one is not handed over as the present ──
def _http(vp, method, path, **kwargs):
    from fastapi.testclient import TestClient

    vp.app.dependency_overrides[vp._get_current_user] = lambda: OWNER
    try:
        return TestClient(vp.app).request(method, path, **kwargs)
    finally:
        vp.app.dependency_overrides.clear()


def _with_frame(vp, *, age=0.0, status="active"):
    state = vp.StreamState(vp.StreamConfig(stream_id="cam", tenant_id="tenant_a", usb_index=1))
    state.status = status
    state.keep_frame(FRAME)
    state._last_frame_clock -= age
    vp.STREAMS["cam"] = state
    return state


def test_a_current_frame_is_answered_with_its_time(vp):
    state = _with_frame(vp, age=3)
    r = _http(vp, "POST", "/v1/streams/cam/snapshot")
    assert r.status_code == 200 and r.content == b"\xff\xd8jpeg"
    assert r.headers["x-frame-captured-at"] == state.last_frame_at.isoformat()
    assert state.last_frame_at.tzinfo is not None
    assert r.headers["x-frame-age-seconds"] == "3"
    assert (r.headers["x-frame-stale"], r.headers["x-stream-status"]) == ("false", "active")


@pytest.mark.parametrize(("age", "status"), [(0, "error"), (0, "inactive"), (3600, "active")])
def test_a_stale_frame_is_given_only_when_asked_for(vp, age, status):
    state = _with_frame(vp, age=age, status=status)
    state.error_count = 11
    refused = _http(vp, "POST", "/v1/streams/cam/snapshot")
    assert refused.status_code == 409 and b"jpeg" not in refused.content
    given = _http(vp, "POST", "/v1/streams/cam/snapshot?allow_stale=true")
    assert given.status_code == 200 and given.content == b"\xff\xd8jpeg"
    for r in (refused, given):
        assert r.headers["x-frame-captured-at"] == state.last_frame_at.isoformat()
        assert r.headers["x-frame-age-seconds"] == str(age)
        assert (r.headers["x-frame-stale"], r.headers["x-stream-status"]) == ("true", status)
        assert r.headers["x-capture-failures"] == "11"


@pytest.mark.parametrize("query", ["", "?allow_stale=true"])
def test_another_tenant_learns_nothing_of_the_frame(vp, query):
    _with_frame(vp, age=3600).config.tenant_id = "tenant_b"
    r = _http(vp, "POST", f"/v1/streams/cam/snapshot{query}")
    assert r.status_code == 404 and b"jpeg" not in r.content
    assert not [name for name in r.headers if name.startswith(("x-frame", "x-stream", "x-capt"))]


def test_a_running_stream_listed_before_a_failed_one_is_not_dropped(vp, monkeypatch):
    monkeypatch.setattr(vp, "MAX_CONCURRENT_STREAMS", 2)
    monkeypatch.setattr(vp, "MAX_STREAMS_PER_TENANT", 2)

    async def run():
        await _create(vp, 1)
        await vp.create_stream(vp.CreateStreamRequest(stream_id="failed", usb_index=2), user=OWNER)
        vp.STREAMS["failed"].status = "error"
        await vp.create_stream(vp.CreateStreamRequest(stream_id="new", usb_index=3), user=OWNER)

    asyncio.run(run())
    assert list(vp.STREAMS) == ["cam", "new"]


def test_a_healthy_loop_never_calls_its_own_frame_stale(vp):
    """Between two frames: one sleep and an inference that used its whole 30 s."""
    assert _with_frame(vp, age=vp.FRAME_INTERVAL_SEC + 30).frame_is_current


def test_the_media_servers_picture_admits_its_time_is_unknown(vp, monkeypatch):
    server = MediaServer(OK)
    server.answer.set()
    streams = sys.modules["routers.streams"]
    monkeypatch.setattr(streams, "_client", lambda: server)
    _with_frame(vp, status="error")
    streams.registry.register(
        stream_id="cam", tenant_id="tenant_a", source_url="usb:1", created_at="t"
    )
    r = _http(vp, "GET", "/v1/streams/cam/snapshot")
    assert r.status_code == 200 and r.content == b"IMG"
    assert r.headers["x-frame-captured-at"] == "unknown"
    assert r.headers["x-stream-status"] == "error"


@pytest.fixture
def loop(vp, monkeypatch):
    """The real capture loop over a list of captures; it stops when the list is empty."""
    from tests_v9.service_module import load_service_main

    for name in MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = load_service_main(str(VIDEO), required_attrs=("process_stream_loop",))
    sources = []

    def run(cfg, frames):
        async def capture(source):
            sources.append(source)
            if not frames:
                raise asyncio.CancelledError
            return frames.pop(0)

        async def no_wait(seconds):
            return None

        monkeypatch.setattr(module, "async_capture", capture)
        monkeypatch.setattr(module.asyncio, "sleep", no_wait)
        state = module.StreamState(
            module.StreamConfig(stream_id="cam", tenant_id="tenant_a", **cfg)
        )
        module.STREAMS["cam"] = state
        asyncio.run(module.process_stream_loop("cam"))
        return state

    return module, run, sources


def test_failed_captures_do_not_renew_the_frame_or_reach_inference(loop, monkeypatch):
    module, run, _sources = loop
    inferred = []

    async def infer(frame, cfg):
        inferred.append(frame)
        return {"detections": []}

    monkeypatch.setattr(module, "run_inference", infer)
    kept = []
    real = module.StreamState.keep_frame
    monkeypatch.setattr(
        module.StreamState, "keep_frame", lambda self, f: (kept.append(f), real(self, f))[1]
    )
    state = run({"usb_index": 1, "detection_interval_sec": 0}, [FRAME] + [None] * 11)
    assert (state.status, state.error_count, len(inferred), len(kept)) == ("error", 11, 1, 1)
    assert not state.frame_is_current
    body = _http(module, "GET", "/v1/streams/cam").json()
    captured = datetime.fromisoformat(body["last_frame_at"])
    # The detection is dated by its frame, so an old result cannot pass for a new one.
    assert captured == datetime.fromisoformat(body["last_detection_at"]) == state.last_frame_at


# ── the source is named, never guessed ──
@pytest.mark.parametrize("source", [{}, {"rtsp_url": ""}, {"usb_index": None}])
def test_a_stream_without_a_source_is_refused(vp, source):
    r = _http(vp, "POST", "/v1/streams", json={"stream_id": "cam", **source})
    assert r.status_code == 422, r.text
    assert "usb_index" in r.json()["detail"]
    assert not vp.STREAMS and vp.events == []


def test_the_loop_opens_no_camera_nobody_named(loop):
    _module, run, sources = loop
    state = run({}, [FRAME])
    assert sources == [] and state.status == "error" and not state.holds_slot


def test_camera_zero_is_a_source_when_named(vp):
    async def run():
        await _create(vp, 0)
        return await vp.get_stream("cam", user=OWNER), await vp.list_streams(user=OWNER)

    one, listed = asyncio.run(run())
    assert one["source_configured"] is True and one["config"]["usb_index"] == 0
    assert listed["streams"][0]["source_configured"] is True
    assert sys.modules["routers.streams"].registry.get("cam").source_url == "usb:0"


@pytest.mark.parametrize("name", ["rtsp_url", "http_url"])
def test_a_camera_with_an_address_is_registered_under_it(vp, name):
    address = f"{name[:4]}://93.184.216.34/live"

    async def run():
        await vp.create_stream(
            vp.CreateStreamRequest(stream_id="cam", **{name: address}), user=OWNER
        )

    asyncio.run(run())
    assert sys.modules["routers.streams"].registry.get("cam").source_url == address


# ── the model is one the edge route serves ──
def test_a_model_no_route_serves_is_refused(vp):
    body = {"stream_id": "cam", "usb_index": 1, "ai_model": "crop_growth_demo"}
    assert _http(vp, "POST", "/v1/streams", json=body).status_code == 422
    assert not vp.STREAMS
    with pytest.raises(ValueError):
        vp.StreamConfig(stream_id="cam", ai_model="crop_growth_demo")


def test_the_served_model_is_accepted_and_shown(vp):
    body = {"stream_id": "cam", "usb_index": 1, "ai_model": "pest_yolov8"}
    assert _http(vp, "POST", "/v1/streams", json=body).status_code == 200
    assert _http(vp, "GET", "/v1/streams/cam").json()["config"]["ai_model"] == "pest_yolov8"


# ── the id is a name, not a piece of the media server's address ──
@pytest.mark.parametrize(
    "stream_id", ["cam.live.flv?x=", "cam -i /etc/passwd", "../cam", "cam#", "cam&", "", "a" * 65]
)
def test_an_id_cannot_point_at_another_stream(vp, stream_id):
    body = {"stream_id": stream_id, "usb_index": 1}
    assert _http(vp, "POST", "/v1/streams", json=body).status_code == 422
    assert not vp.STREAMS


def test_an_order_nobody_waits_for_leaves_no_traceback(vp, monkeypatch):
    server = MediaServer(OK)
    streams = sys.modules["routers.streams"]
    monkeypatch.setattr(streams, "_client", lambda: server)
    complaints = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda _l, c: complaints.append(c))
        await _create(vp, 1)
        asked = asyncio.create_task(vp.record_start("cam", user=OWNER))
        assert await asyncio.to_thread(server.asked.wait, 5)
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)
        await vp.stop_stream("cam", user=OWNER)  # the order now ends in a 404 nobody hears
        server.answer.set()
        while len(server.calls) < 2:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        gc.collect()

    asyncio.run(run())
    assert complaints == []
