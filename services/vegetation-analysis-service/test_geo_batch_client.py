"""One pool per all_fields request; isolation and 8-way bound are per request."""

import asyncio
from collections import Counter
from datetime import UTC, datetime

import httpx
import main
import pytest
import vegetation_runtime as runtime
from fastapi import HTTPException
from routers import analysis

from shared.security import decision_service_auth

pytestmark = pytest.mark.unit


def _wire(monkeypatch, during_get):
    clients = []
    original = httpx.AsyncClient

    def factory(**kwargs):
        index = len(clients)

        async def handler(request):
            return await during_get(index, request)

        client = original(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    async def catalog(tenant):
        return [{"id": f"{tenant}_{n}"} for n in range(19)]

    monkeypatch.setattr(runtime.httpx, "AsyncClient", factory)
    monkeypatch.setattr(main, "list_fields_from_platform", catalog)
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": token})
    return clients


def test_overlapping_requests_keep_tenant_connections_separate(monkeypatch):
    active, peak, owners = Counter(), Counter(), {}

    async def get(index, request):
        tenant = request.headers["x-tenant-id"]
        field = request.url.path.split("/")[3]
        owners.setdefault(index, set()).add(tenant)
        active[tenant] += 1
        peak[tenant] = max(peak[tenant], active[tenant])
        await asyncio.sleep(0)
        active[tenant] -= 1
        if field.endswith("_9"):
            return httpx.Response(503)
        point = {
            "datetime": datetime.now(UTC).date().isoformat(),
            "mean": 0.3,
            "scene_id": "s",
            "valid_pixel_ratio": 1.0,
            "quality_gate_passed": True,
        }
        return httpx.Response(
            200,
            json={
                "field_id": field,
                "index": "ndvi",
                "available": True,
                "real_data": True,
                "points": [point],
            },
        )

    clients = _wire(monkeypatch, get)

    async def run():
        a, b = await asyncio.gather(analysis.all_fields(token="a"), analysis.all_fields(token="b"))
        for tenant, result in (("a", a), ("b", b)):
            assert result["count"] == 19
            for i, row in enumerate(result["fields"]):
                assert row["field_id"] == f"{tenant}_{i}"
                assert row["available"] is (i != 9)
        assert peak == {"a": 8, "b": 8}
        assert len(clients) == 2 and list(owners.values()) == [{"a"}, {"b"}]
        assert all(client.is_closed for client in clients)
        await analysis.all_fields(token="a")
        assert len(clients) == 3 and clients[2].is_closed

    asyncio.run(run())


def test_cancellation_releases_the_single_client(monkeypatch):
    async def run():
        started = asyncio.Event()
        waiting = asyncio.Event()
        count = 0

        async def get(index, request):
            nonlocal count
            count += 1
            if count == 8:
                started.set()
            await waiting.wait()

        clients = _wire(monkeypatch, get)
        task = asyncio.create_task(analysis.all_fields(token="a"))
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(clients) == 1 and clients[0].is_closed

    asyncio.run(run())


def test_other_tenant_and_later_reads_do_not_borrow_batch(monkeypatch):
    visits = []

    async def get(index, request):
        visits.append((index, request.headers["x-tenant-id"]))
        return httpx.Response(503)

    clients = _wire(monkeypatch, get)

    async def run():
        async with runtime.raster_batch("one"):
            await runtime._current_ndvi_from_raster("1", tenant_id="one")
            await runtime._current_ndvi_from_raster("2", tenant_id="two")
            await runtime._current_ndvi_from_raster("3", tenant_id="one")
            assert not clients[0].is_closed and clients[1].is_closed
        await runtime._current_ndvi_from_raster("4", tenant_id="one")
        assert visits == [(0, "one"), (1, "two"), (0, "one"), (2, "one")]
        assert all(client.is_closed for client in clients)

    asyncio.run(run())


def test_failed_sibling_drains_active_reads_before_closing_client(monkeypatch):
    async def run():
        clients = _wire(monkeypatch, None)
        busy = asyncio.Event()
        blocked = asyncio.Event()
        releases = []

        async def read(fid, tenant_id):
            if fid.endswith("_0"):
                await busy.wait()
                raise RuntimeError("field decoder failed")
            busy.set()
            try:
                await blocked.wait()
            finally:
                releases.append(clients[0].is_closed)

        monkeypatch.setattr(main, "_current_ndvi_from_raster", read)
        monkeypatch.setattr(runtime, "VEGETATION_NDVI_BATCH_READ", False)
        with pytest.raises((ExceptionGroup, RuntimeError)):
            await asyncio.wait_for(analysis.all_fields(token="a"), timeout=3)
        assert releases and not any(releases)
        assert clients[0].is_closed

    asyncio.run(run())


@pytest.mark.parametrize(
    ("answer", "status", "reason"),
    [
        (httpx.ReadTimeout("slow"), 503, "ReadTimeout"),
        (httpx.Response(504), 503, "504"),
        (httpx.Response(200, json={"tenant_id": "b"}), 502, "HTTPException 502"),
        (httpx.Response(200, content=b"<html>canary"), 502, "JSONDecodeError"),
        (httpx.Response(200, content=b"\xffcanary"), 502, "UnicodeDecodeError"),
    ],
)
def test_a_failed_batch_says_why_in_the_log(monkeypatch, caplog, answer, status, reason):
    """A time limit, an error of the raster service and a bad answer look the same to the caller."""

    async def get(index, request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    _wire(monkeypatch, get)
    monkeypatch.setattr(runtime, "RASTER_SERVICE_TOKEN", "token")
    monkeypatch.setattr(runtime.logger, "propagate", True)
    with caplog.at_level("WARNING", runtime.logger.name), pytest.raises(HTTPException) as failed:
        asyncio.run(runtime.current_ndvi_batch(["1"], "a"))
    assert failed.value.status_code == status
    assert failed.value.__cause__ is None and failed.value.__context__ is None
    (line,) = caplog.messages
    assert reason in line and "tenant=a" in line and "canary" not in caplog.text


@pytest.mark.parametrize("token", ["canary\n", "canary ", "canary-é"])
def test_a_malformed_service_token_never_reaches_the_log(monkeypatch, caplog, token):
    """The HTTP library quotes a refused header, and with it the token, in its error."""
    monkeypatch.setattr(runtime, "RASTER_SERVICE_TOKEN", token)
    monkeypatch.setattr(runtime, "FIELD_SERVICE_TENANT_ASSERTION_KEY", "k" * 32)
    monkeypatch.setattr(runtime, "VEGETATION_PREFER_RASTER", True)
    monkeypatch.setattr(runtime, "VEGETATION_PREFER_CANONICAL_OBSERVATIONS", True)
    headers = {"X-Agent-Token": token}
    monkeypatch.setattr(decision_service_auth, "decision_service_auth_headers", lambda: headers)
    tenant = "00000000-0000-0000-0000-00000000000a"
    snapshot = dict.fromkeys(
        ("field_id", "snapshot_hash", "data_available_at", "quality_gate", "indices", "source"), "x"
    )
    monkeypatch.setattr(runtime.logger, "propagate", True)
    calls = {
        "batch": lambda: runtime.current_ndvi_batch(["1"], "a"),
        "catalogue": lambda: runtime.list_fields_from_platform("a"),
        "field": lambda: runtime._load_field_from_db("1", "a"),
        "series": lambda: runtime._real_timeseries_from_raster("1", "ndvi", 30, "a"),
        "bundle": lambda: runtime._real_observation_bundle_from_raster("1", "a", ["ndvi"]),
        "canonical": lambda: runtime._canonical_observation_bundle_from_indicators(
            "1", "a", "s", ["ndvi"]
        ),
        "evidence": lambda: runtime._push_vegetation_evidence(snapshot, tenant),
    }

    async def run():
        # A real connection: a stand-in for the transport does not check headers.
        server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        for name in (
            "RASTER_SERVICE_URL",
            "FIELD_SERVICE_URL",
            "DECISION_SERVICE_URL",
            "INDICATORS_SERVICE_URL",
        ):
            monkeypatch.setattr(runtime, name, url)
        async with server:
            for call in calls.values():
                try:
                    await call()
                except HTTPException:
                    pass

    with caplog.at_level("DEBUG"), caplog.at_level("DEBUG", runtime.logger.name):
        asyncio.run(run())
    said = [r.getMessage() for r in caplog.records if r.name == runtime.logger.name]
    assert len(said) == len(calls)
    assert "canary" not in caplog.text


def test_a_failed_field_load_or_publication_logs_no_error_text(monkeypatch, caplog):
    import nats

    async def broken(*args, **kwargs):
        error = OSError("nats://user:canary@host refused")
        if "error_cb" in kwargs:
            await kwargs["error_cb"](error)
        raise error

    monkeypatch.setattr(runtime, "FEATURE_SENTINEL_DB_FIELDS", True)
    monkeypatch.setattr(runtime, "_load_field_from_db", broken)
    monkeypatch.setattr(runtime, "_nc", None)
    monkeypatch.setattr(nats, "connect", broken)
    monkeypatch.setattr(runtime.logger, "propagate", True)

    async def run():
        await runtime.load_field("1", "a")
        return await runtime._publish_analysis("1", "a", {}, "s", event_id="e")

    assert asyncio.run(run())["published"] is False
    said = [r.getMessage() for r in caplog.records if r.name == runtime.logger.name]
    assert [line for line in said if line.startswith("db_field_load_error") and "OSError" in line]
    assert "NATS transport error: OSError" in said
    assert "NATS publish failed: OSError" in said and "canary" not in caplog.text


@pytest.mark.parametrize("status", ["canary", 700, False, None])
def test_log_kind_only_reports_a_valid_http_status(status):
    error = RuntimeError("canary")
    error.status_code = status
    assert runtime._kind(error) == "RuntimeError"
