"""Transport-to-schema witnesses with real HTTPX and durable temporary files."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def no_environment_proxy(monkeypatch):
    """RESPX owns transport; host proxy setup must not decide tenant/replay outcomes."""
    for key in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def sync(tmp_path, monkeypatch):
    mod = load("edge_transport_recovery", "services/edge-inference/sync_service.py")
    monkeypatch.setenv("EDGE_DEVICE_ID", "edge-device-1")
    return mod.CloudSyncService("https://edge.example.test", "synthetic", str(tmp_path))


def observation():
    return {"field_id": "field-1", "timestamp": "2026-09-01T10:30:00+00:00", "value": 0.75}


@pytest.mark.asyncio
async def test_timeout_restart_replay_keeps_entire_envelope(sync, respx_mock):
    route = respx_mock.post("https://edge.example.test/v1/edge/sync")
    route.mock(side_effect=httpx.ReadTimeout("synthetic timeout"))
    assert await sync.sync_result("pest_detection", observation()) is False
    original = json.loads(route.calls[0].request.content)
    saved = json.loads(next(Path(sync.sync_dir).glob("*.json")).read_text(encoding="utf-8"))
    assert saved == original
    model = load(
        "edge_ingress_model", "services/sahool-platform/api/edge_models.py"
    ).EdgeSyncRequest
    parsed = model.model_validate(saved)
    assert parsed.field_id == "field-1"
    assert parsed.device_id == "edge-device-1"
    assert parsed.occurred_at.isoformat() == observation()["timestamp"]
    route.mock(
        return_value=httpx.Response(
            200, json={"status": "duplicate_ignored", "idempotency_key": saved["idempotency_key"]}
        )
    )
    restarted = type(sync)(sync.cloud_url, sync.token, sync.sync_dir)
    assert await restarted.process_queue() == 1
    assert json.loads(route.calls[-1].request.content) == original
    assert restarted.queue_size() == 0


@pytest.mark.parametrize(
    "receipt",
    [
        {"status": "ok"},
        {"status": "stored"},
        {"status": "stored", "idempotency_key": "wrong"},
        {"status": "duplicate_ignored", "idempotency_key": "wrong"},
    ],
)
@pytest.mark.asyncio
async def test_http_200_without_matching_receipt_is_not_sync_success(sync, respx_mock, receipt):
    route = respx_mock.post("https://edge.example.test/v1/edge/sync")
    route.mock(return_value=httpx.Response(200, json=receipt))
    assert await sync.sync_result("pest_detection", observation()) is False
    assert sync.queue_size() == 1
    sent = json.loads(route.calls[0].request.content)
    restarted = type(sync)(sync.cloud_url, sync.token, sync.sync_dir)
    assert await restarted.process_queue() == 0
    assert restarted.queue_size() == 1
    route.mock(
        return_value=httpx.Response(
            200, json={"status": "stored", "idempotency_key": sent["idempotency_key"]}
        )
    )
    assert await restarted.process_queue() == 1
    assert restarted.queue_size() == 0
    assert all(json.loads(call.request.content) == sent for call in route.calls)


def test_offline_envelope_has_identity_and_distinct_measurements(sync):
    sync.queue_result("pest_detection", observation())
    sync.queue_result("pest_detection", observation())
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in Path(sync.sync_dir).glob("*.json")]
    assert len({r["idempotency_key"] for r in rows}) == 2
    assert all(r["field_id"] == "field-1" and r["device_id"] == "edge-device-1" for r in rows)
    assert all(r["occurred_at"] == observation()["timestamp"] for r in rows)


@pytest.mark.parametrize(
    "changed", [{"field_id": None}, {"field_id": ""}, {"timestamp": "2026-09-01T10:00:00"}]
)
def test_invalid_identity_or_time_cannot_enter_queue(sync, changed):
    with pytest.raises(ValueError):
        sync.queue_result("pest_detection", {**observation(), **changed})
    assert sync.queue_size() == 0


@pytest.mark.asyncio
async def test_write_failure_never_sends(sync, monkeypatch, respx_mock):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sync, "_persist", broken)
    with pytest.raises(OSError):
        await sync.sync_result("pest_detection", observation())
    assert len(respx_mock.calls) == 0


@pytest.mark.asyncio
async def test_legacy_queue_file_without_stored_device_identity_is_retained_not_relabelled(
    sync, monkeypatch, respx_mock
):
    """A pre-envelope queue file carries no device identity; the current process env
    must not supply one at replay (a replaced device would inherit old readings)."""
    route = respx_mock.post("https://edge.example.test/v1/edge/sync").mock(
        return_value=httpx.Response(200, json={"status": "stored", "idempotency_key": "x" * 32})
    )
    legacy = {
        "type": "pest_detection",
        "data": {"field_id": "field-1", "timestamp": "2026-09-01T10:30:00+00:00"},
        "idempotency_key": "x" * 32,
    }
    (Path(sync.sync_dir) / "legacy.json").write_text(json.dumps(legacy), encoding="utf-8")
    monkeypatch.setenv("EDGE_DEVICE_ID", "replacement-device")
    assert await sync.process_queue() == 0
    assert route.call_count == 0
    assert sync.queue_size() == 1
    retained = json.loads((Path(sync.sync_dir) / "legacy.json").read_text(encoding="utf-8"))
    assert "replacement-device" not in json.dumps(retained)


@pytest.mark.asyncio
async def test_legacy_queue_file_with_stored_device_identity_replays_that_identity(
    sync, monkeypatch, respx_mock
):
    route = respx_mock.post("https://edge.example.test/v1/edge/sync").mock(
        return_value=httpx.Response(200, json={"status": "stored", "idempotency_key": "y" * 32})
    )
    legacy = {
        "type": "pest_detection",
        "data": {
            "field_id": "field-1",
            "device_id": "original-device",
            "timestamp": "2026-09-01T10:30:00+00:00",
        },
        "idempotency_key": "y" * 32,
    }
    (Path(sync.sync_dir) / "legacy.json").write_text(json.dumps(legacy), encoding="utf-8")
    monkeypatch.setenv("EDGE_DEVICE_ID", "replacement-device")
    assert await sync.process_queue() == 1
    sent = json.loads(route.calls[0].request.content)
    assert sent["device_id"] == "original-device"
    assert sync.queue_size() == 0


def _dead_letter_files(sync) -> list[Path]:
    return sorted((Path(sync.sync_dir) / "dead_letter").glob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_permanent_rejection_moves_the_item_to_dead_letter_not_the_retry_queue(
    sync, respx_mock, status
):
    """حقلٌ غير موجود (404) أو جسمٌ مرفوض لا تُصلحه إعادة المحاولة: كان يبقى في الطابور
    ويُعاد إرساله كلّ دورة إلى الأبد فيُنمّي /data/sync_queue."""
    route = respx_mock.post("https://edge.example.test/v1/edge/sync").mock(
        return_value=httpx.Response(status, json={"detail": "field_not_found"})
    )
    assert await sync.sync_result("pest_detection", observation()) is False
    assert sync.queue_size() == 0
    [moved] = _dead_letter_files(sync)
    assert json.loads(moved.read_text(encoding="utf-8")) == json.loads(
        route.calls[0].request.content
    )

    assert await sync.process_queue() == 0
    assert route.call_count == 1  # لا إعادة إرسال


@pytest.mark.asyncio
async def test_queued_item_rejected_permanently_on_replay_is_dead_lettered(sync, respx_mock):
    sync.queue_result("pest_detection", observation())
    route = respx_mock.post("https://edge.example.test/v1/edge/sync").mock(
        return_value=httpx.Response(404, json={"detail": "field_not_found"})
    )
    assert await sync.process_queue() == 0
    assert sync.queue_size() == 0
    assert len(_dead_letter_files(sync)) == 1
    assert await sync.process_queue() == 0
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        httpx.Response(500, json={}),
        httpx.Response(503, json={}),
        httpx.Response(429, json={}),
        httpx.ReadTimeout("synthetic timeout"),
        httpx.ConnectError("synthetic refused"),
    ],
)
async def test_transient_failures_stay_in_the_retry_queue(sync, respx_mock, outcome):
    respx_mock.post("https://edge.example.test/v1/edge/sync").mock(side_effect=[outcome, outcome])
    assert await sync.sync_result("pest_detection", observation()) is False
    assert sync.queue_size() == 1
    assert await sync.process_queue() == 0
    assert sync.queue_size() == 1
    assert _dead_letter_files(sync) == []


def test_ingress_rejects_missing_top_level_identity():
    model = load(
        "edge_ingress_validation", "services/sahool-platform/api/edge_models.py"
    ).EdgeSyncRequest
    with pytest.raises(ValueError):
        model.model_validate({"type": "pest_detection", "data": observation()})


# ── W0-07 (scout-1): the envelope carries its tenant, sent in service mode ──────────────────
_KEY = "w0-07-edge-assertion-key-0123456789abcdef"
_TENANT_B = "22222222-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_a_tenant_envelope_is_sent_as_a_service_with_its_own_tenant(tmp_path, respx_mock):
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    mod = load("edge_transport_w0_07", "services/edge-inference/sync_service.py")
    svc = mod.CloudSyncService(
        "https://edge.example.test",
        "legacy-bearer",
        str(tmp_path),
        agent_token="agent",
        assertion_key=_KEY,
    )
    route = respx_mock.post("https://edge.example.test/v1/edge/sync")
    route.mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "status": "stored",
                "idempotency_key": json.loads(req.content)["idempotency_key"],
            },
        )
    )
    data = {**observation(), "device_id": "dev-1"}
    assert await svc.sync_result("pest_detection", data, tenant_id=_TENANT_B) is True
    request = route.calls[0].request
    assert json.loads(request.content)["tenant_id"] == _TENANT_B, request.content
    assert "authorization" not in request.headers, "the shared bearer must not speak for B"
    assert request.headers["x-agent-token"] == "agent", request.headers
    claims = verify_tenant_assertion(
        request.headers["x-tenant-assertion"],
        {"current": _KEY},
        "edge-inference",
        _TENANT_B,
        expected_method="POST",
        expected_path="/v1/edge/sync",
        expected_request_id=request.headers["x-request-id"],
    )
    assert claims.tenant_id == _TENANT_B, claims


@pytest.mark.asyncio
async def test_a_tenant_envelope_without_an_assertion_key_stays_queued(tmp_path, respx_mock):
    mod = load("edge_transport_w0_07_nokey", "services/edge-inference/sync_service.py")
    svc = mod.CloudSyncService("https://edge.example.test", "legacy-bearer", str(tmp_path))
    route = respx_mock.post("https://edge.example.test/v1/edge/sync")
    data = {**observation(), "device_id": "dev-1"}
    assert await svc.sync_result("pest_detection", data, tenant_id=_TENANT_B) is False
    assert not route.called, "never sent under the bearer's tenant instead"
    assert svc.queue_size() == 1, "kept for a retry once the key is configured"


@pytest.mark.asyncio
async def test_one_sender_and_cancelled_delivery_reuses_key(sync, monkeypatch):
    import asyncio

    gate = asyncio.Event()
    started = asyncio.Event()
    keys = []

    async def send(client, item):
        keys.append(item["idempotency_key"])
        started.set()
        await gate.wait()

    monkeypatch.setattr(sync, "_send", send)
    task = asyncio.create_task(sync.sync_result("pest_detection", observation()))
    await asyncio.wait_for(started.wait(), 5)
    try:
        assert await asyncio.wait_for(sync.process_queue(), 5) == 0
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    gate.set()
    assert await sync.process_queue() == 1
    assert keys == [keys[0]] * 2 and sync.queue_size() == 0


@pytest.mark.asyncio
async def test_complete_envelope_needs_no_rewrite_and_blank_tenant_cannot_fall_back(
    sync, monkeypatch
):
    first = sync.queue_result("pest_detection", observation())
    envelope = json.loads(first.read_text(encoding="utf-8"))
    first.write_text(json.dumps(dict(envelope, tenant_id="")), encoding="utf-8")
    other = sync.queue_result("pest_detection", observation())

    def full(*args):
        raise OSError("disk full")

    async def send(client, item):
        sync._headers(item)

    monkeypatch.setattr(sync, "_persist", full)
    monkeypatch.setattr(sync, "_send", send)
    assert await sync.process_queue() == 1
    assert first.exists() and not other.exists()


@pytest.mark.parametrize(
    "damage", [{"value": float("nan")}, {"timestamp": 1}, {"timestamp": ""}, {"occurred_at": None}]
)
def test_invalid_observation_cannot_poison_durable_queue(sync, damage):
    with pytest.raises(ValueError):
        sync.queue_result("pest_detection", observation() | damage)
    assert not list(Path(sync.sync_dir).iterdir())


@pytest.mark.asyncio
async def test_failed_dead_letter_move_retains_original_and_retries_it(
    sync, respx_mock, monkeypatch
):
    sync.queue_result("pest_detection", observation())
    original = next(Path(sync.sync_dir).glob("*.json"))
    contents = original.read_bytes()
    route = respx_mock.post("https://edge.example.test/v1/edge/sync").mock(
        return_value=httpx.Response(404, json={"detail": "field_not_found"})
    )

    def blocked_move(*args):
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as m:
        m.setattr(sync, "_dead_letter", blocked_move)
        assert await sync.process_queue() == 0
    assert original.read_bytes() == contents and sync.queue_size() == 1
    assert not _dead_letter_files(sync)
    assert await sync.process_queue() == 0
    assert sync.queue_size() == 0 and len(_dead_letter_files(sync)) == 1
    assert route.call_count == 2
