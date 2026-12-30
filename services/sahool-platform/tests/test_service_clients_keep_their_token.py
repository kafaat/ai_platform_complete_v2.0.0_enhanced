"""A header the HTTP library refuses is quoted in its error text, and the header is a secret.

A raster service token saved with a line break at its end is enough: every call then failed with
the token in the answer the caller got. The decision client trims its own token, so its header
refused here is another one.
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest
from api import decision_service_client, raster_service_client
from fastapi import HTTPException

pytestmark = pytest.mark.unit

TOKEN = "canary-service-token-of-32-characters"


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
