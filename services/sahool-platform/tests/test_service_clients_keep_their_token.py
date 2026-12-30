"""The error text of an HTTP library quotes the header or the address, and either is a secret.

A raster service token saved with a line break at its end is enough: every call then failed with
the token in the answer the caller got. The decision client trims its own token, so its header
refused here is another one.
"""

from __future__ import annotations

import re
import socket
import sys
import threading
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from api import alert_senders, decision_service_client, lab_store, raster_service_client
from api.alert_delivery import ChannelMessage
from api.routers import field_ai_context, fields
from core.alert_delivery import WebhookChannel
from fastapi import HTTPException

pytestmark = pytest.mark.unit

TOKEN = "canary-service-token-of-32-characters"


@contextmanager
def _listener(answer):
    """A local server that reads one request and answers ``answer``, or hangs up."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(5)

        def serve():
            with suppress(OSError), server.accept()[0] as peer:
                peer.settimeout(5)
                # All of the request: closing with a part unread resets the connection instead.
                got = b""
                while b"\r\n\r\n" not in got and (part := peer.recv(65536)):
                    got += part
                head, _, body = got.partition(b"\r\n\r\n")
                size = re.search(rb"(?i)content-length: *(\d+)", head)
                left = int(size[1]) - len(body) if size else 0
                while left > 0 and (part := peer.recv(65536)):
                    left -= len(part)
                peer.sendall(answer)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.getsockname()[1]}"
        with suppress(OSError):  # releases an accept nobody called
            socket.create_connection(server.getsockname(), 1).close()
        thread.join(6)


@pytest.fixture(autouse=True)
def _a_token_with_a_line_break(monkeypatch):
    for name in ("SAHOOL_AGENT_TOKEN", "DECISION_SERVICE_TOKEN", "DECISION_SERVICE_AUTH_TOKEN"):
        monkeypatch.setenv(name, TOKEN + "\n")
    # A local listener that answers nothing: the header is refused after the connection opens.
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"http://127.0.0.1:{server.getsockname()[1]}"
        for name in ("RASTER_SERVICE_URL", "DECISION_SERVICE_URL"):
            monkeypatch.setenv(name, url)
        monkeypatch.setattr(raster_service_client, "raster_service_url", lambda: url)
        monkeypatch.setattr(decision_service_client, "decision_service_url", lambda: url)
        yield


@pytest.mark.parametrize(
    "call",
    [
        lambda: raster_service_client.raster_get_json("/v1/x", tenant_id="t"),
        lambda: raster_service_client.raster_post_json("/v1/x", tenant_id="t"),
        lambda: raster_service_client.raster_get_raw("/v1/x", authorization=f"Bearer {TOKEN}\n"),
        lambda: decision_service_client.decision_get_json("/v1/x", tenant_id=TOKEN + "\n"),
        lambda: decision_service_client.decision_post_json("/v1/x", {}, tenant_id=TOKEN + "\n"),
    ],
    ids=["raster get", "raster post", "raster bytes", "decision get", "decision post"],
)
async def test_a_refused_header_is_not_quoted_to_the_caller(call):
    with pytest.raises(HTTPException) as refused:
        await call()
    assert refused.value.status_code == 502
    assert TOKEN in str(refused.value.__cause__), "the library no longer quotes it: test is empty"
    assert TOKEN not in str(refused.value.detail)
    assert "LocalProtocolError" in str(refused.value.detail)


@pytest.mark.parametrize("answer", [b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n", b""])
def test_the_address_of_the_alert_webhook_is_not_told_to_the_reader_of_the_analysis(answer):
    """Whoever has the address can post to it."""
    with _listener(answer) as url:
        channel = WebhookChannel(f"{url}/hooks/{TOKEN}")
        sent = channel.send([{"code": "x", "severity": "critical"}], {})
    assert sent["delivered"] == 0
    assert sent["error"] == ("http_404" if answer else "RemoteProtocolError")


@pytest.mark.parametrize(
    ("path", "headers", "answer", "said"),
    [
        ("/sms", {"Authorization": f"Bearer {TOKEN}\n"}, b"", "http_error: ValueError"),
        (f"/bot{TOKEN}\n/send", {}, b"", "http_error: InvalidURL"),
        (f"/bot{TOKEN}/send", {}, b"HTTP/1.1 401 No\r\nContent-Length: 0\r\n\r\n", "http_401"),
        (f"/bot{TOKEN}/send", {}, b"", "http_error: RemoteDisconnected"),
    ],
)
def test_a_provider_key_is_not_quoted_in_the_delivery_record(path, headers, answer, said):
    with _listener(answer) as url:
        assert alert_senders._post_json(url + path, {}, headers) == (False, said)


def _message(channel):
    return ChannelMessage(channel, "high", "to@farm", "عنوان", "نصّ")


def test_the_mail_and_push_libraries_text_is_not_kept_in_the_delivery_record(monkeypatch):
    def refused(*_, **__):
        raise RuntimeError(f"login refused for {TOKEN}")

    async def push(*_):
        refused()

    monkeypatch.setattr(alert_senders, "SMTP_HOST", "mail")
    monkeypatch.setattr(alert_senders, "SMTP_USER", "user")
    monkeypatch.setattr(alert_senders.smtplib, "SMTP", refused)
    monkeypatch.setattr(alert_senders, "fcm_push_active", lambda: True)
    monkeypatch.setattr(alert_senders, "send_push", push)
    assert alert_senders._send_email(_message("email")) == (
        alert_senders.CHANNEL_EMAIL,
        False,
        "smtp_error: RuntimeError",
    )
    assert alert_senders._send_push(_message("push")) == (
        alert_senders.CHANNEL_PUSH,
        False,
        "push fcm_v1_error: RuntimeError",
    )


@pytest.mark.parametrize(
    ("reader", "more"),
    [
        ("_optional_active_season", ()),
        ("_optional_events", (5,)),
        ("_optional_drawings", ()),
        ("_optional_alerts", ()),
        ("_optional_recommendations", ()),
    ],
)
async def test_the_advisor_is_told_which_read_failed_and_not_the_database_text(
    reader, more, caplog
):
    class _Down:
        def __getattr__(self, _name):
            raise ConnectionError(f"could not reach db.internal as {TOKEN}")

    _, warning = await getattr(field_ai_context, reader)(_Down(), "f", "t", *more)
    assert warning.startswith("تعذّر جلب ") and warning.endswith(" (ConnectionError)")
    assert "field f" in caplog.text and "could not reach db.internal" in caplog.text


async def test_a_failed_soil_or_timeline_read_does_not_quote_the_database(monkeypatch, caplog):
    def down(*_, **__):
        raise ConnectionError(f"could not reach db.internal as {TOKEN}")

    warnings = []
    user = SimpleNamespace(tenant_id="t")
    await lab_store.read_approved_soil_lab(SimpleNamespace(transaction=down), user, "f", warnings)
    assert warnings == ["تعذّر جلب تحليل التربة المعتمد (ConnectionError)"]
    assert "field f" in caplog.text and "could not reach db.internal" in caplog.text
    monkeypatch.setattr(fields.platform_runtime, "_DB_POOL", object())
    answer = await fields.field_unified_timeline("f", user=user)
    assert re.fullmatch(r"تعذّر جلب الخطّ الزمنيّ \(\w+\)", answer["error"])


async def test_a_refused_header_is_not_kept_with_the_relayed_dispatch(monkeypatch):
    # The worker's image has the modules of api/ at its top level.
    monkeypatch.syspath_prepend(str(Path(decision_service_client.__file__).parent))
    before = set(sys.modules)
    try:
        import irrigation_dispatch_relay_worker as worker

        status, body = await worker._default_post(TOKEN + "\n", {})
    finally:
        for name in set(sys.modules) - before:
            del sys.modules[name]
    assert status == 502
    assert body == {"detail": "decision-service unavailable: LocalProtocolError"}
