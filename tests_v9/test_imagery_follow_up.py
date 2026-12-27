"""Behavioral contract witnesses; database semantics live in the PG16 suite."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import jwt
import pytest
from fastapi import FastAPI, HTTPException

from shared.contracts.imagery_followup import (
    ImageryFollowUpRequest,
    request_digest,
    request_identity,
)

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
TENANT = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/raster-service"))
    import follow_up_runtime
    import follow_up_store
    import follow_up_worker

    spec = importlib.util.spec_from_file_location(
        "follow_up_router_witness", ROOT / "services/raster-service/routers/follow_up.py"
    )
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    return SimpleNamespace(
        runtime=follow_up_runtime, store=follow_up_store, worker=follow_up_worker, router=router
    )


@pytest.fixture
def bearer(monkeypatch):
    key = secrets.token_urlsafe(48)
    monkeypatch.setenv("JWT_SECRET", key)
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "development")

    def sign(tenant=TENANT, **extra):
        return "Bearer " + jwt.encode(
            {
                "sub": "witness",
                "tenant_id": tenant,
                "iss": "sahool-auth",
                "aud": "sahool",
                "exp": datetime.now(UTC) + timedelta(minutes=5),
                **extra,
            },
            key,
            algorithm="HS256",
        )

    return sign


@pytest.fixture
def ownership():
    connection = SimpleNamespace(fetchval=AsyncMock(return_value=TENANT))
    tenants = []

    @asynccontextmanager
    async def transaction(tenant):
        tenants.append(tenant)
        yield connection

    return SimpleNamespace(transaction=transaction, connection=connection, tenants=tenants)


def body(**kwargs):
    return ImageryFollowUpRequest(season_id="season", execution_request_id="exec_1", **kwargs)


def row():
    now = datetime.now(UTC)
    return {
        "tenant_id": TENANT,
        "request_id": request_identity(TENANT, "field", "exec_1"),
        "field_id": "field",
        "request_hash": request_digest(body()),
        "attempts": 1,
        "status": "pending",
        "due_at": now + timedelta(days=5),
        "expires_at": now + timedelta(days=12),
        "request_payload": {"time_basis": "delivery_receipt_received_at", "receipt_id": "receipt"},
        "reason_code": None,
        "result_payload": None,
    }


def test_identity_is_stable_and_unambiguous():
    assert request_identity(TENANT, "field", "exec") == request_identity(TENANT, "field", "exec")
    assert request_identity(TENANT, "a|b", "c") != request_identity(TENANT, "a", "b|c")
    assert request_identity(TENANT, "field", "exec") != request_identity(OTHER, "field", "exec")
    assert request_digest(body(indicators=["NDMI", "ndvi"])) == request_digest(body())
    assert request_digest(body(days_after=6)) != request_digest(body())


@pytest.mark.parametrize("indicators", [[], ["vv"], ["ndvi", "ndmi", "ndvi"]])
def test_unsupported_products_rejected(indicators):
    with pytest.raises(ValueError):
        body(indicators=indicators)


def test_receipt_clock_and_scope(modules):
    anchor = datetime.now(UTC) - timedelta(days=1)
    ctx = {
        "tenant_id": TENANT,
        "field_id": "field",
        "season_id": "season",
        "execution_request_id": "exec_1",
        "time_basis": "delivery_receipt_received_at",
        "receipt_id": "receipt",
        "received_at": anchor.isoformat(),
    }
    due, end = modules.runtime.bind_receipt(TENANT, "field", body(), ctx)
    assert due == anchor + timedelta(days=5)
    assert end == due + timedelta(days=7)
    for key in ("tenant_id", "field_id", "season_id", "execution_request_id", "time_basis"):
        with pytest.raises(HTTPException) as exc:
            modules.runtime.bind_receipt(TENANT, "field", body(), {**ctx, key: "forged"})
        assert exc.value.status_code == 409
    with pytest.raises(HTTPException):
        modules.runtime.bind_receipt(
            TENANT, "field", body(), {**ctx, "received_at": "2026-01-01T00:00:00"}
        )


def test_scene_quality_time_and_provider_are_required(modules):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    valid = {
        "item_id": "s1",
        "provider": "cdse",
        "datetime": "2026-01-03T00:00:00Z",
        "cloud_cover_pct": 20,
        "cloud_cover_known": True,
    }
    invalid = [{**valid, "cloud_cover_pct": v} for v in (None, float("nan"), -1, 50)]
    invalid += [{**valid, "datetime": "2025-12-31T00:00:00Z"}, {**valid, "provider": "unknown"}]
    invalid += [{**valid, "cloud_cover_known": False, "cloud_cover_pct": 0}]
    assert modules.runtime.select_scene(invalid, start, end) is None
    assert modules.runtime.select_scene(invalid + [valid], start, end) == valid


@pytest.mark.asyncio
async def test_real_bridge_reaches_real_router_and_replays(monkeypatch, modules, bearer, ownership):
    app = FastAPI()
    app.include_router(modules.router.router)
    app.state.follow_up_ready = True
    monkeypatch.setenv("RASTER_FOLLOWUP_TENANTS", TENANT)
    stored = row()
    store = SimpleNamespace(
        get=AsyncMock(side_effect=[None, stored]),
        enqueue=AsyncMock(return_value=stored),
        transaction=ownership.transaction,
    )
    monkeypatch.setattr(modules.runtime, "store", store)
    admission = AsyncMock(
        return_value=(stored["request_payload"], stored["due_at"], stored["expires_at"])
    )
    monkeypatch.setattr(modules.runtime, "admission_payload", admission)
    spec = importlib.util.spec_from_file_location(
        "followup_bridge_witness",
        ROOT / "services/vegetation-analysis-service/post_execution_bridge.py",
    )
    bridge_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge_module)
    original = httpx.AsyncClient
    monkeypatch.setattr(
        bridge_module.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.ASGITransport(app=app), **kw),
    )
    bridge = bridge_module.PostExecutionBridge()
    args = dict(
        field_id="field",
        season_id="season",
        execution_request_id="exec_1",
        tenant_id=TENANT,
        authorization=bearer(),
        days_after=5,
        indicators=["ndvi", "ndmi"],
    )
    first = await bridge.schedule_follow_up(**args)
    second = await bridge.schedule_follow_up(**args)
    assert first == second
    assert first["time_basis"] == "delivery_receipt_received_at"
    assert first["request"]["outcome_verified"] is False
    assert store.enqueue.await_count == admission.await_count == 1
    assert "Authorization" not in str(store.enqueue.call_args)
    assert ownership.tenants == [TENANT, TENANT]


@pytest.mark.asyncio
async def test_api_auth_conflicts_failures_and_status_scope(
    monkeypatch, modules, bearer, ownership
):
    app = FastAPI()
    app.include_router(modules.router.router)
    app.state.follow_up_ready = True
    monkeypatch.setenv("RASTER_FOLLOWUP_TENANTS", TENANT)
    store = SimpleNamespace(get=AsyncMock(return_value=row()), transaction=ownership.transaction)
    monkeypatch.setattr(modules.runtime, "store", store)
    url = "/v1/fields/field/imagery-ingestion-requests"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://witness"
    ) as client:
        for auth, header, expected in [
            (None, None, 401),
            ("Bearer forged", None, 401),
            (bearer(), OTHER, 403),
            (bearer(exp=datetime.now(UTC) - timedelta(minutes=1)), None, 401),
        ]:
            headers = {"Authorization": auth} if auth else {}
            if header:
                headers["X-Tenant-Id"] = header
            assert (
                await client.post(url, json=body().model_dump(), headers=headers)
            ).status_code == expected
            assert (await client.get(url + "/request", headers=headers)).status_code == expected
        assert store.get.await_count == 0
        assert ownership.tenants == []
        result = await client.post(
            url, json=body(days_after=6).model_dump(), headers={"Authorization": bearer()}
        )
        assert result.status_code == 409
        result = await client.get(
            url.replace("/field/", "/other/") + "/request", headers={"Authorization": bearer()}
        )
        assert result.status_code == 404
        store.get.side_effect = ConnectionError("must-not-leak-secret")
        result = await client.post(
            url, json=body().model_dump(), headers={"Authorization": bearer()}
        )
        assert result.status_code == 503 and "must-not-leak" not in result.text
        app.state.follow_up_ready = False
        assert (
            await client.post(url, json=body().model_dump(), headers={"Authorization": bearer()})
        ).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["post", "get"])
@pytest.mark.parametrize(
    "owner,expected", [(TENANT, 200), (OTHER, 404), (None, 404), ("down", 503)]
)
async def test_field_ownership_is_checked_before_replay_or_status(
    monkeypatch, modules, bearer, ownership, method, owner, expected
):
    app = FastAPI()
    app.include_router(modules.router.router)
    app.state.follow_up_ready = True
    monkeypatch.setenv("RASTER_FOLLOWUP_TENANTS", TENANT)
    store = SimpleNamespace(get=AsyncMock(return_value=row()), transaction=ownership.transaction)
    monkeypatch.setattr(modules.runtime, "store", store)
    if owner == "down":
        ownership.connection.fetchval.side_effect = ConnectionError("private-db-detail")
    else:
        ownership.connection.fetchval.return_value = owner
    # Even a surrounding context cannot override the verified JWT tenant; restore it after.
    token = modules.router.REQ_TENANT.set(OTHER)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://witness"
        ) as client:
            url = "/v1/fields/field/imagery-ingestion-requests"
            kwargs = {"headers": {"Authorization": bearer()}}
            if method == "get":
                url += "/" + row()["request_id"]
            else:
                kwargs["json"] = body().model_dump()
            response = await client.request(method, url, **kwargs)
        assert response.status_code == (202 if method == "post" and expected == 200 else expected)
        assert "private-db-detail" not in response.text
        assert ownership.tenants == [TENANT]
        assert ownership.connection.fetchval.await_args.args[1:] == (TENANT, "field")
        assert store.get.await_count == int(owner == TENANT)
        assert modules.router.REQ_TENANT.get() == OTHER
    finally:
        modules.router.REQ_TENANT.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,status,reason",
    [
        ("scene", "waiting_for_scene", "no_suitable_scene"),
        ("transient", "retry_wait", "catalog_unavailable"),
        ("permanent", "failed", "radiometry_unresolved"),
        ("timeout", "retry_wait", "upstream_timeout"),
        ("success", "dispatched", None),
    ],
)
async def test_worker_failure_policy(modules, kind, status, reason):
    store = SimpleNamespace(
        claim=AsyncMock(return_value=row()), settle=AsyncMock(return_value=True)
    )

    async def process(*args):
        if kind == "scene":
            raise modules.worker.RetryLater("no_suitable_scene", no_scene=True)
        if kind == "transient":
            raise modules.worker.RetryLater("catalog_unavailable")
        if kind == "permanent":
            raise modules.worker.PermanentFailure("radiometry_unresolved")
        if kind == "timeout":
            raise TimeoutError
        return {"jobs": [{"item_id": 1}]}

    assert await modules.worker.run_once(store, TENANT, process)
    values = store.settle.call_args.kwargs
    assert values["status"] == status and values.get("reason") == reason
    if kind == "scene":
        assert values["delay_seconds"] == 21600


@pytest.mark.asyncio
async def test_killed_worker_does_not_acknowledge(modules):
    store = SimpleNamespace(claim=AsyncMock(return_value=row()), settle=AsyncMock())

    async def process(*args):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await modules.worker.run_once(store, TENANT, process)
    store.settle.assert_not_awaited()


def test_retry_backoff_is_bounded(modules):
    for attempt in (1, 2, 10, 1000000):
        assert 1 <= modules.worker.retry_delay(attempt) <= 3600


@pytest.mark.asyncio
async def test_adapter_pins_scene_and_recovers_partial_handoff(monkeypatch, modules):
    import db_persist
    import stac_search

    now = datetime.now(UTC)
    claim = row()
    claim.update(due_at=now - timedelta(days=1), expires_at=now + timedelta(days=6))
    claim["request_payload"].update(
        processing_version=modules.runtime.canonical_processing_version(),
        geometry={"type": "Polygon", "coordinates": [[[44, 15], [45, 15], [45, 16], [44, 15]]]},
        geometry_revision=3,
        bbox=[44, 15, 45, 16],
        indicators=["ndmi", "ndvi"],
    )
    scene = {
        "item_id": "scene-1",
        "provider": "cdse",
        "datetime": now.isoformat(),
        "cloud_cover_pct": 10,
        "cloud_cover_known": True,
    }
    # Clearer, but it shows only the field's west edge.
    corner = {**scene, "item_id": "corner", "cloud_cover_pct": 0, "bbox": [43, 14, 44.1, 17]}
    search = AsyncMock(return_value={"items": [corner, {**scene, "bbox": [43, 14, 46, 17]}]})
    monkeypatch.setattr(stac_search, "stac_search", search)
    calls = []

    async def enqueue(**kw):
        calls.append(kw)
        if len(calls) == 2:
            return None  # second product fails after first durable hand-off
        return {"status": "planned", "run_id": 1, "item_id": len(calls)}

    monkeypatch.setattr(db_persist, "enqueue_single_scene_process", enqueue)

    @asynccontextmanager
    async def tx(tenant):
        assert tenant == TENANT
        yield SimpleNamespace(fetchval=AsyncMock(return_value=1))

    progress = {}

    async def save(_row, value):
        import copy

        progress.clear()
        progress.update(copy.deepcopy(value))
        return True

    store = SimpleNamespace(transaction=tx, owns=AsyncMock(return_value=True), save_progress=save)
    with pytest.raises(modules.worker.RetryLater):
        await modules.runtime.process(claim, store)
    assert [j["indicator"] for j in progress["jobs"]] == ["ndmi"]
    claim["result_payload"] = progress.copy()
    result = await modules.runtime.process(claim, store)
    assert [c["index_name"] for c in calls] == ["ndmi", "ndvi", "ndvi"]
    assert search.await_count == 1  # retries never silently switch scene
    assert {j["indicator"] for j in result["jobs"]} == {"ndvi", "ndmi"}
    assert all(c["scene_id"] == "scene-1" and c["geometry_revision"] == 3 for c in calls)
    assert result["observation_verified"] is False


@pytest.mark.asyncio
async def test_adapter_cannot_emit_after_lease_loss(monkeypatch, modules):
    import db_persist

    claim = row()
    claim["request_payload"].update(
        processing_version=modules.runtime.canonical_processing_version(), indicators=["ndvi"]
    )
    claim["result_payload"] = {"scene": {"item_id": "scene"}, "jobs": []}

    @asynccontextmanager
    async def tx(_tenant):
        yield SimpleNamespace(fetchval=AsyncMock(return_value=1))

    store = SimpleNamespace(transaction=tx, owns=AsyncMock(return_value=False))
    enqueue = AsyncMock()
    monkeypatch.setattr(db_persist, "enqueue_single_scene_process", enqueue)
    with pytest.raises(modules.worker.PermanentFailure, match="lease_lost"):
        await modules.runtime.process(claim, store)
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("item_id", [None, 27])
async def test_ready_handoff_requires_canonical_queue_reference(monkeypatch, modules, item_id):
    import db_persist

    claim = row()
    claim["request_payload"].update(
        processing_version=modules.runtime.canonical_processing_version(),
        indicators=["ndvi"],
        geometry_revision=3,
        geometry={"type": "Polygon", "coordinates": []},
    )
    claim["result_payload"] = {
        "scene": {"item_id": "scene", "datetime": "2026-10-17T00:00:00Z", "provider": "cdse"},
        "jobs": [],
    }

    @asynccontextmanager
    async def tx(_tenant):
        yield SimpleNamespace(fetchval=AsyncMock(return_value=1))

    store = SimpleNamespace(
        transaction=tx,
        owns=AsyncMock(return_value=True),
        save_progress=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        db_persist,
        "enqueue_single_scene_process",
        AsyncMock(return_value={"status": "already_ready", "item_id": item_id}),
    )
    if item_id is None:
        with pytest.raises(
            modules.worker.PermanentFailure, match="ready_product_identity_unproven"
        ):
            await modules.runtime.process(claim, store)
        store.save_progress.assert_not_awaited()
    else:
        result = await modules.runtime.process(claim, store)
        assert result["jobs"][0]["item_id"] == item_id
        assert result["jobs"][0]["status"] == "already_ready"


@pytest.fixture
def startup_database(monkeypatch, modules):
    # Only test credential validation before the transaction boundary. No database
    # rows or enforcement are simulated here; those belong to the PG16 suite.
    transaction = Mock(side_effect=RuntimeError("database_boundary_reached"))
    monkeypatch.setattr(modules.runtime, "store", SimpleNamespace(transaction=transaction))
    for key in (
        "DECISION_SERVICE_AUTH_TOKEN",
        "DECISION_SERVICE_TOKEN",
        "JWT_SECRET",
        "JWT_PUBLIC_KEY",
        "SAHOOL_ALLOW_HS256_IN_PROD",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "production")
    return transaction


@pytest.mark.asyncio
async def test_disabled_follow_up_needs_no_credentials_or_database(modules, startup_database):
    await modules.runtime.startup_check(())
    startup_database.assert_not_called()


@pytest.mark.asyncio
async def test_follow_up_requires_canonical_receipt_token_before_database(
    monkeypatch, modules, startup_database
):
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "activation-only-token")
    with pytest.raises(RuntimeError, match="receipt_source_unconfigured"):
        await modules.runtime.startup_check((TENANT,))
    startup_database.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("production_secret", [False, True])
async def test_follow_up_requires_shared_jwt_policy_before_database(
    monkeypatch, modules, startup_database, production_secret
):
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "receipt-test-token")
    if production_secret:
        monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    with pytest.raises(RuntimeError, match="access_token_verification_unconfigured"):
        await modules.runtime.startup_check((TENANT,))
    startup_database.assert_not_called()


@pytest.mark.asyncio
async def test_follow_up_configured_auth_reaches_database_boundary(
    monkeypatch, modules, startup_database
):
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "receipt-test-token")
    monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    monkeypatch.setenv("SAHOOL_ENV", "development")
    with pytest.raises(RuntimeError, match="database_boundary_reached"):
        await modules.runtime.startup_check((TENANT,))
    startup_database.assert_called_once_with(TENANT)


def test_compose_wires_follow_up_auth_and_keeps_activation_token():
    import yaml

    document = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = document["services"]["sahool-raster-service"]["environment"]
    assert env["DECISION_SERVICE_AUTH_TOKEN"] == "${DECISION_SERVICE_AUTH_TOKEN:-}"
    assert env["DECISION_SERVICE_TOKEN"] == "${DECISION_SERVICE_AUTH_TOKEN:-}"
    assert env["RASTER_FOLLOWUP_TENANTS"] == "${RASTER_FOLLOWUP_TENANTS:-}"
    assert env["JWT_PUBLIC_KEY"] == "${JWT_PUBLIC_KEY:-}"
    assert env["JWT_SECRET"] == "${JWT_SECRET:-}"
    assert env["SAHOOL_ENV"] == "${SAHOOL_ENV:-production}"
    assert env["SAHOOL_ALLOW_HS256_IN_PROD"] == "${SAHOOL_ALLOW_HS256_IN_PROD:-false}"


@pytest.mark.asyncio
async def test_follow_up_accepts_production_rsa_without_hmac_migration(
    monkeypatch, modules, startup_database
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    public_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    monkeypatch.setenv(
        "JWT_PUBLIC_KEY",
        public_key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode(),
    )
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "receipt-test-token")
    with pytest.raises(RuntimeError, match="database_boundary_reached"):
        await modules.runtime.startup_check((TENANT,))
    startup_database.assert_called_once_with(TENANT)
