"""Cancellation must retain ownership through the current provider result's settlement."""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import cdse_client
import cdse_recovery as direct
import imagery_source_gate as gate
import pytest
import raster_cdse_processing
import raster_field_runtime
from raster_api_models import ProcessCdseRequest
from raster_runtime_state import JOBS

TENANT = "a7b84e42-0a78-45c0-bb2a-c5c02033b377"


async def entered_native(task, entered):
    for _ in range(500):
        if entered.is_set():
            return
        if task.done():
            await task
        await asyncio.sleep(0.002)
    pytest.fail("native processing did not start")


async def finish_task(task, released, finished):
    released.set()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert await asyncio.to_thread(finished.wait, 2), "native processing leaked past cleanup"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "hold"])
@pytest.mark.parametrize("cancels", [1, 2])
async def test_direct_cancellation_persists_result_or_hold_before_release(
    monkeypatch, tmp_path, outcome, cancels
):
    req = ProcessCdseRequest(
        tenant_id=TENANT,
        bbox=[44, 15, 44.001, 15.001],
        indicators=["ndvi", "ndmi"],
        date_from="2026-10-01",
    )
    job_id = "cdseq_" + uuid4().hex
    row = {
        "tenant_id": TENANT,
        "field_id": "field-1",
        "job_id": job_id,
        "created_at": datetime.now(UTC),
        "result_payload": {},
        "request_payload": {"request": req.model_dump(mode="json"), "gate": None},
        "attempt_count": 1,
    }
    entered, released, finished = threading.Event(), threading.Event(), threading.Event()
    held, events, calls = [False], [], []

    @asynccontextmanager
    async def connection(tenant):
        held[0] = True
        try:
            yield object()
        finally:
            held[0] = False
            events.append(("release",))

    async def claim(conn, tenant):
        return row

    async def settle(conn, current, state, status, delay, error):
        events.append(("settled", status, delay, state.copy()))

    async def bound(field, request, tenant):
        return request

    def process_index(**kw):
        calls.append(kw["index"])
        entered.set()
        try:
            assert released.wait(2)
            if outcome == "hold":
                import httpx

                response = httpx.Response(
                    429,
                    headers={"Retry-After": "21600000"},
                    request=httpx.Request("POST", "https://fixture.invalid/process"),
                )
                response.raise_for_status()
            return b"fake-raster-boundary"
        finally:
            finished.set()

    def persist(subjob, preq):
        JOBS.set(
            subjob, {"status": "completed", "result": {"layer_id": "layer-1", "persisted": True}}
        )

    ctx = SimpleNamespace(
        _jobs=JOBS,
        JobStatus=SimpleNamespace(
            pending="pending", processing="processing", completed="completed", failed="failed"
        ),
        UPLOAD_DIR=str(tmp_path),
        ProcessRequest=lambda **kw: SimpleNamespace(**kw),
        IndicatorKind=lambda x: x,
        SourceFormat=SimpleNamespace(sentinel2_l2a="sentinel2_l2a"),
        BandMapping=lambda: None,
        _run_processing=persist,
        logger=logging.getLogger("recovery-test"),
    )
    monkeypatch.setattr(direct.store, "connection", connection)
    monkeypatch.setattr(direct.store, "claim", claim)
    monkeypatch.setattr(direct.store, "settle", settle)
    monkeypatch.setattr(gate, "enforce_enabled", lambda: False)
    monkeypatch.setattr(cdse_client, "is_configured", lambda: True)
    monkeypatch.setattr(
        cdse_client, "get_client", lambda: SimpleNamespace(process_index=process_index)
    )
    monkeypatch.setattr(raster_field_runtime, "_cdse_request_on_stored_field", bound)
    monkeypatch.setattr(
        raster_field_runtime,
        "_run_cdse_processing",
        lambda jid, field, request: raster_cdse_processing.run_cdse_processing(
            ctx, jid, field, request
        ),
    )
    task = asyncio.create_task(direct.work_one(TENANT))
    try:
        await entered_native(task, entered)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0.01)
            assert held[0], "durable job lock released before native result is settled"
            assert not task.done()
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == ["ndvi"], "shutdown started another index"
        assert events[-1] == ("release",)
        (settled,) = [e for e in events if e[0] == "settled"]
        assert settled[1] == "pending"
        if outcome == "hold":
            assert settled[2] >= 21600, "provider Retry-After disappeared during cancellation"
            assert settled[3]["remaining"] == ["ndvi", "ndmi"]
        else:
            assert settled[3]["cdse_results"] == {"ndvi": "layer-1"}
            assert settled[3]["cdse_persisted"] == {"ndvi": True}
            assert settled[3]["remaining"] == ["ndmi"]
    finally:
        await finish_task(task, released, finished)


@pytest.mark.asyncio
async def test_direct_cancel_during_field_lookup_preserves_unstarted_work(monkeypatch):
    req = ProcessCdseRequest(
        tenant_id=TENANT, bbox=[44, 15, 44.001, 15.001], indicators=["ndvi"], date_from="2026-10-01"
    )
    row = {
        "tenant_id": TENANT,
        "field_id": "field-1",
        "job_id": "cdseq_" + uuid4().hex,
        "created_at": datetime.now(UTC),
        "result_payload": {},
        "request_payload": {"request": req.model_dump(mode="json"), "gate": None},
        "attempt_count": 1,
    }
    entered, released = asyncio.Event(), asyncio.Event()
    events = []

    @asynccontextmanager
    async def connection(tenant):
        try:
            yield object()
        finally:
            events.append("release")

    async def claim(conn, tenant):
        return row

    async def settle(conn, current, state, status, delay, error):
        events.append((status, delay, error, state["remaining"], state["cdse_failed"]))

    async def bound(field, request, tenant):
        entered.set()
        await released.wait()
        return request

    def forbidden(*args):
        pytest.fail("shutdown started provider processing after field lookup")

    monkeypatch.setattr(direct.store, "connection", connection)
    monkeypatch.setattr(direct.store, "claim", claim)
    monkeypatch.setattr(direct.store, "settle", settle)
    monkeypatch.setattr(gate, "enforce_enabled", lambda: False)
    monkeypatch.setattr(cdse_client, "is_configured", lambda: True)
    monkeypatch.setattr(raster_field_runtime, "_cdse_request_on_stored_field", bound)
    monkeypatch.setattr(raster_field_runtime, "_run_cdse_processing", forbidden)
    task = asyncio.create_task(direct.work_one(TENANT))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == [("pending", 0.0, "worker_interrupted", ["ndvi"], {}), "release"]
    finally:
        released.set()
        if not task.done():
            await task
