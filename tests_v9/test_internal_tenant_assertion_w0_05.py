"""W0-05 (findings fields-5 / routes-5): the shared service token no longer chooses the tenant.

``/internal/fields/{id}/state`` and ``/internal/events/ai-advice`` used to take ``tenant_id``
from the query or body behind ``SAHOOL_AGENT_TOKEN`` alone, which about twenty services hold.
Now the caller must also present ``X-Tenant-Assertion`` (shared.security.service_tenant_assertion)
signed with ``PLATFORM_TENANT_ASSERTION_KEY`` for exactly that tenant, request and path, and be
in the caller allowlist. Negative control: before the change, each 401/403 case below was a 503
(database not enabled), i.e. the request reached the tenant's data.
"""

from __future__ import annotations

import os
import sys

import pytest
from fastapi import HTTPException

from shared.security.tenant_assertion_headers import tenant_assertion_headers

pytestmark = pytest.mark.unit

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")
TOKEN = "unit-service-token-value"
KEY = "w0-05-platform-assertion-key-0123456789"
TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
STATE_PATH = "/internal/fields/fld_1/state"
ADVICE_PATH = "/internal/events/ai-advice"


@pytest.fixture(scope="module")
def app_mod():
    pytest.importorskip("fastapi")
    added = CORE not in sys.path
    if added:
        sys.path.insert(0, CORE)
    import api.main as m

    yield m
    if added and CORE in sys.path:
        sys.path.remove(CORE)


@pytest.fixture()
def client(app_mod, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", KEY)
    monkeypatch.delenv("PLATFORM_INTERNAL_ALLOWED_CALLERS", raising=False)
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "development")

    # No database at all (no fake connection either): a request that gets past the tenant gate
    # reaches `get_pool()`, which answers 503 "database not enabled". That 503 is the proof the
    # request got past the gate; every refusal below happens before it. The positive case on a
    # real database (RLS applied to the asserted tenant) is
    # tests_v9/test_internal_tenant_assertion_live_pg.py.
    monkeypatch.setattr(app_mod, "_DB_POOL", None)
    # No `with`: the app's lifespan (database start-up retries) is not what this file measures.
    yield TestClient(app_mod.app, raise_server_exceptions=False)


DB_DISABLED = "قاعدة البيانات غير مفعّلة"


def _reached_db(r) -> bool:
    return r.status_code == 503 and DB_DISABLED in r.text


def _signed(tenant: str, path: str, method: str, service: str = "supervisor-agent", key=KEY):
    return tenant_assertion_headers(
        key=key, key_id="current", service=service, tenant_id=tenant, method=method, path=path
    )


def _state(client, headers):
    return client.get(STATE_PATH, params={"tenant_id": TENANT_A}, headers=headers)


def test_valid_token_and_query_tenant_without_assertion_is_401(client):
    r = _state(client, {"X-Agent-Token": TOKEN})
    assert r.status_code == 401, r.text
    assert not _reached_db(r), "no tenant connection may open before the assertion"


def test_assertion_for_another_tenant_is_403(client):
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_B, STATE_PATH, "GET")}
    r = _state(client, headers)
    assert r.status_code == 403, r.text
    assert not _reached_db(r), "tenant A data was reached with an assertion for B"


def test_caller_outside_allowlist_is_403(client):
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, STATE_PATH, "GET", service="raster")}
    r = _state(client, headers)
    assert r.status_code == 403, r.text
    assert "caller_not_allowed" in r.text, r.text


def test_assertion_for_another_path_or_key_is_403(client):
    other_path = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, "/internal/fields/f2/state", "GET")}
    assert _state(client, other_path).status_code == 403, "assertion replayed on another field"
    wrong_key = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, STATE_PATH, "GET", key="x" * 40)}
    assert _state(client, wrong_key).status_code == 403, "assertion signed with an unknown key"


def test_missing_key_fails_closed_503(client, monkeypatch):
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_KEY")
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, STATE_PATH, "GET")}
    r = _state(client, headers)
    assert r.status_code == 503, r.text
    assert "tenant_assertion_unavailable" in r.text, f"must fail on the key, not the DB: {r.text}"


def test_service_token_still_checked_first(client):
    r = _state(client, _signed(TENANT_A, STATE_PATH, "GET"))
    assert r.status_code == 403, f"no service token must stay 403, got {r.status_code}"


def test_valid_assertion_reaches_the_tenant_scope(client):
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, STATE_PATH, "GET")}
    r = _state(client, headers)
    assert _reached_db(r), f"a valid assertion must get past the gate to the DB: {r.text}"


@pytest.mark.parametrize(
    ("tenant_id", "extra_query", "detail"),
    [
        ("not-a-uuid", "", "invalid_water_preopen_tenant"),
        ("AAAAAAAA-AAAA-4AAA-AAAA-AAAAAAAAAAAA", "", "invalid_water_preopen_tenant"),
        (TENANT_A, "&duration_ms=61000", "invalid_water_preopen_parameters"),
        (TENANT_A, "&canonical=true", "invalid_water_preopen_parameters"),
    ],
)
def test_water_preopen_rejects_invalid_scope_before_checking_the_assertion(
    client, tenant_id, extra_query, detail
):
    target = (
        f"{STATE_PATH}?tenant_id={tenant_id}&water_preopen=1"
        f"&device_id=valve-1&duration_ms=60000{extra_query}"
    )

    response = client.get(target, headers={"X-Agent-Token": TOKEN})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail


def test_unsigned_water_preopen_with_valid_parameters_is_401(client, monkeypatch):
    from secrets import token_urlsafe

    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", token_urlsafe(32))
    target = (
        f"{STATE_PATH}?tenant_id={TENANT_A}&water_preopen=1"
        "&device_id=valve-1&duration_ms=60000&dispatch_authorization_id=dispatch-test"
    )

    response = client.get(target, headers={"X-Agent-Token": TOKEN})

    assert response.status_code == 401, response.text


def test_signed_water_preopen_requires_a_device_binding(client, monkeypatch):
    from secrets import token_urlsafe

    key = token_urlsafe(32)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
    monkeypatch.delenv("ACTUATOR_WATER_ASSERTION_ALLOWED_CALLERS", raising=False)
    target = f"{STATE_PATH}?tenant_id={TENANT_A}&water_preopen=1&duration_ms=60000"
    headers = _signed(TENANT_A, target, "GET", service="actuator-service", key=key)

    response = client.get(target, headers=headers)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "invalid_water_preopen_parameters"


@pytest.mark.parametrize("opening", ["0", "-1", "one", "1.5"])
def test_signed_water_preopen_needs_a_real_opening_number(client, monkeypatch, opening):
    from secrets import token_urlsafe

    key = token_urlsafe(32)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
    monkeypatch.delenv("ACTUATOR_WATER_ASSERTION_ALLOWED_CALLERS", raising=False)
    target = (
        f"{STATE_PATH}?tenant_id={TENANT_A}&water_preopen=1&device_id=valve-1&duration_ms=60000"
        f"&execution_plan_id=plan-1&run_opening={opening}"
    )
    headers = _signed(TENANT_A, target, "GET", service="actuator-service", key=key)
    assert client.get(target, headers=headers).status_code == 422


def test_signed_water_preopen_hands_on_the_plan_and_the_opening(client, monkeypatch):
    from secrets import token_urlsafe

    from api import irrigation_runtime_orchestrator as orchestrator

    key, said = token_urlsafe(32), {}

    async def verdict(**named):
        said.update(named)
        return {"allowed": False, "reason": "automatic_run_evidence_changed"}

    monkeypatch.setattr(orchestrator, "automatic_irrigation_preopen", verdict)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
    monkeypatch.delenv("ACTUATOR_WATER_ASSERTION_ALLOWED_CALLERS", raising=False)
    target = (
        f"{STATE_PATH}?tenant_id={TENANT_A}&water_preopen=1&device_id=valve-1&duration_ms=60000"
        "&dispatch_authorization_id=auth-1&execution_plan_id=plan-1&run_opening=2"
    )
    headers = _signed(TENANT_A, target, "GET", service="actuator-service", key=key)
    answer = client.get(target, headers=headers)
    assert (answer.status_code, answer.json()["allowed"]) == (200, False), answer.text
    assert (said["execution_plan_id"], said["run_opening"]) == ("plan-1", 2)
    assert said["dispatch_authorization_id"] == "auth-1"
    # What was signed is what is read: another opening under the same signature is refused.
    changed = client.get(target.replace("run_opening=2", "run_opening=3"), headers=headers)
    assert changed.status_code in (401, 403), changed.text


def test_ai_advice_without_assertion_is_401_and_wrong_tenant_403(client):
    body = {"tenant_id": TENANT_A, "field_id": "fld_1", "question": "q"}
    r = client.post(ADVICE_PATH, json=body, headers={"X-Agent-Token": TOKEN})
    assert r.status_code == 401, r.text
    signed_b = _signed(TENANT_B, ADVICE_PATH, "POST", service="ai_agronomist")
    r = client.post(ADVICE_PATH, json=body, headers={"X-Agent-Token": TOKEN, **signed_b})
    assert r.status_code == 403, r.text
    assert not _reached_db(r), "the advice event reached a tenant without a valid claim"
    signed_a = _signed(TENANT_A, ADVICE_PATH, "POST", service="ai_agronomist")
    r = client.post(ADVICE_PATH, json=body, headers={"X-Agent-Token": TOKEN, **signed_a})
    assert _reached_db(r), f"a valid advice assertion must get past the gate: {r.text}"


def _advisor_user_headers(*, tenant_id=TENANT_A, user_id="agronomist-33"):
    from api import platform_runtime
    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema(
        tenant_id=tenant_id, user_id=user_id, role=UserRole.AGRONOMIST, name_ar="مختص زراعي"
    )
    return {
        "X-Agent-Token": TOKEN,
        **_signed(TENANT_A, STATE_PATH, "GET", service="ai_agronomist"),
        "Authorization": f"Bearer {platform_runtime.create_token(user)}",
        "X-User-Id": "agronomist-33",
    }


@pytest.mark.parametrize("authorization", [None, "Bearer invalid"])
def test_farm_scope_requires_a_valid_bearer_before_the_field_read(
    client, monkeypatch, authorization
):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "on")
    headers = {
        "X-Agent-Token": TOKEN,
        **_signed(TENANT_A, STATE_PATH, "GET", service="ai_agronomist"),
    }
    if authorization is not None:
        headers["Authorization"] = authorization
    response = _state(client, headers)
    assert response.status_code == 401, response.text


@pytest.mark.parametrize(
    ("tenant_id", "user_id", "expected_status"),
    [
        (TENANT_B, "agronomist-33", 403),
        (TENANT_A, "agronomist-44", 403),
        (TENANT_A, "agronomist-33", 503),
    ],
)
def test_farm_scope_binds_the_field_actor_to_the_asserted_tenant_and_requester(
    client, monkeypatch, tenant_id, user_id, expected_status
):
    from api import platform_runtime
    from core.jwt_denylist import InMemoryDenylist

    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "on")
    monkeypatch.setattr(platform_runtime, "_DENYLIST", InMemoryDenylist())
    response = _state(client, _advisor_user_headers(tenant_id=tenant_id, user_id=user_id))
    assert response.status_code == expected_status, response.text
    if expected_status == 503:
        assert _reached_db(response), response.text


@pytest.mark.parametrize(
    ("auth_status", "expected_status"), [("revoked", 401), ("unverifiable", 503)]
)
def test_owner_field_state_check_handles_stale_or_unverifiable_sessions(
    client, monkeypatch, auth_status, expected_status
):
    from api import platform_runtime

    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "on")
    monkeypatch.setattr(platform_runtime, "_is_production", lambda: True)
    monkeypatch.setattr(platform_runtime, "revocation_status", lambda *_: auth_status)
    response = _state(client, _advisor_user_headers())
    assert response.status_code == expected_status, response.text
    if expected_status == 503:
        assert response.json()["detail"]["code"] == "token_revocation_unverifiable"


def test_farm_enforcement_keeps_the_signed_tenant_only_audit_contract(client, monkeypatch):
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "on")
    response = client.post(
        ADVICE_PATH,
        json={"tenant_id": TENANT_A, "question": "q"},
        headers={"X-Agent-Token": TOKEN, **_signed(TENANT_A, ADVICE_PATH, "POST", "ai_agronomist")},
    )
    assert _reached_db(response), response.text


def test_replay_is_refused_and_production_requires_a_replay_store(app_mod, monkeypatch):
    from api.service_token_auth import PLATFORM_INTERNAL, verify_request_tenant

    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", KEY)
    signed = _signed(TENANT_A, STATE_PATH, "GET")
    headers = {k.lower(): v for k, v in signed.items()}
    used: set[str] = set()

    def claim_once(key):
        if key in used:
            raise HTTPException(403, "tenant_assertion_replayed")
        used.add(key)

    kwargs = {"method": "GET", "path": STATE_PATH, "headers": headers, "tenant_id": TENANT_A}
    assert verify_request_tenant(PLATFORM_INTERNAL, claim_once=claim_once, **kwargs) == TENANT_A
    with pytest.raises(HTTPException) as replay:
        verify_request_tenant(PLATFORM_INTERNAL, claim_once=claim_once, **kwargs)
    assert replay.value.status_code == 403, replay.value.detail

    monkeypatch.setenv("SAHOOL_ENV", "production")
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(HTTPException) as no_store:
        verify_request_tenant(PLATFORM_INTERNAL, **{**kwargs, "headers": headers})
    assert no_store.value.status_code == 503, no_store.value.detail


@pytest.mark.asyncio
async def test_ai_agronomist_signs_the_tenant_it_verified(monkeypatch):
    import httpx

    from services.ai_agronomist import ai_evidence_runtime as runtime
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    monkeypatch.setattr(runtime, "AGENT_TOKEN", "unit-credential")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", KEY)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"persisted": True})

    client_cls = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_cls(transport=transport, **kw))
    event = await runtime._record_ai_advice_event(
        tenant_id=TENANT_A,
        field_id="fld_1",
        question="q",
        evidence_ids=[],
        confidence=0.1,
        selected_imagery_date=None,
        endpoint_mode="chat",
    )
    assert event["status"] == "recorded", event
    request = seen[0]
    claims = verify_tenant_assertion(
        request.headers["X-Tenant-Assertion"],
        {"current": KEY},
        "ai_agronomist",
        TENANT_A,
        expected_method="POST",
        expected_path=ADVICE_PATH,
        expected_request_id=request.headers["X-Request-Id"],
    )
    assert claims.tenant_id == TENANT_A, claims

    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_KEY")
    seen.clear()
    skipped = await runtime._record_ai_advice_event(
        tenant_id=TENANT_A,
        field_id="fld_1",
        question="q",
        evidence_ids=[],
        confidence=0.1,
        selected_imagery_date=None,
        endpoint_mode="chat",
    )
    assert skipped["status"] == "skipped", skipped
    assert seen == [], "an unsigned advice event was sent"


# ── W0-07: /v1/edge/sync in service mode (the edge-inference channel, its own key) ──────────
EDGE_KEY = "w0-07-edge-sync-assertion-key-0123456789abcdef"
INBOUND_EDGE_KEY = "w0-07-inbound-edge-assertion-key-0123456789"


def _edge_request(headers: dict[str, str]):
    from starlette.requests import Request

    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/edge/sync",
        "raw_path": b"/v1/edge/sync",
        "headers": raw,
        "query_string": b"",
    }
    return Request(scope)


def _edge_signed(tenant: str, service: str = "edge-inference", key: str = EDGE_KEY):
    return tenant_assertion_headers(
        key=key,
        key_id="current",
        service=service,
        tenant_id=tenant,
        method="POST",
        path="/v1/edge/sync",
    )


def test_edge_sync_service_mode_writes_for_the_signed_tenant_only(app_mod, monkeypatch):
    from api.routers.edge import edge_sync_actor

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("EDGE_SYNC_TENANT_ASSERTION_KEY", EDGE_KEY)
    # The inbound hop's key (video-processor / platform BFF -> edge) is a different key.
    monkeypatch.setenv("EDGE_TENANT_ASSERTION_KEY", INBOUND_EDGE_KEY)
    monkeypatch.delenv("EDGE_SYNC_ALLOWED_CALLERS", raising=False)
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_REDIS_URL", raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "development")

    ok = edge_sync_actor(_edge_request({"X-Agent-Token": TOKEN, **_edge_signed(TENANT_B)}))
    assert str(ok.tenant_id) == TENANT_B, ok
    assert ok.user_id == "service:edge-inference", ok

    swapped = {"X-Agent-Token": TOKEN, **_edge_signed(TENANT_A), "X-Tenant-Id": TENANT_B}
    with pytest.raises(HTTPException) as exc:
        edge_sync_actor(_edge_request(swapped))
    assert exc.value.status_code == 403, exc.value.detail

    # The platform-internal key does not open the edge channel, and vice versa.
    with pytest.raises(HTTPException) as other_key:
        edge_sync_actor(_edge_request({"X-Agent-Token": TOKEN, **_edge_signed(TENANT_B, key=KEY)}))
    assert other_key.value.status_code == 403, other_key.value.detail

    # A caller of the edge holds only the inbound key: it cannot sign as edge-inference here.
    with pytest.raises(HTTPException) as inbound_key:
        edge_sync_actor(
            _edge_request({"X-Agent-Token": TOKEN, **_edge_signed(TENANT_B, key=INBOUND_EDGE_KEY)})
        )
    assert inbound_key.value.status_code == 403, inbound_key.value.detail

    with pytest.raises(HTTPException) as stranger:
        edge_sync_actor(
            _edge_request({"X-Agent-Token": TOKEN, **_edge_signed(TENANT_B, service="raster")})
        )
    assert stranger.value.status_code == 403, stranger.value.detail

    with pytest.raises(HTTPException) as no_token:
        edge_sync_actor(_edge_request(_edge_signed(TENANT_B)))
    assert no_token.value.status_code == 403, "service mode without the service token"


def test_edge_sync_without_service_headers_still_needs_a_bearer(app_mod):
    from api.routers.edge import edge_sync_actor

    with pytest.raises(HTTPException) as exc:
        edge_sync_actor(_edge_request({}), authorization=None)
    assert exc.value.status_code == 401, exc.value.detail


# ── DW-01 / DW-02: the two single-writer routes take the tenant only from the assertion ─────
#
# Over HTTP and the real handlers. A refusal must happen before any tenant connection opens
# (the 503 "database not enabled" proof above), so deleting `verify_platform_internal_tenant`
# from a handler turns each 401/403 below into that 503.
DELIVERY_PATH = "/internal/notifications/delivery/attempts"
LISTING_PATH = "/internal/market/sales-listings"


def _delivery_body(tenant: str, action: str = "claim"):
    payload = {"tenant_id": tenant, "alert_key": "dw01-k", "channel": "push"}
    if action == "report":
        payload.update(claim_token="00000000-0000-0000-0000-000000000001", status="sent")
    return {"action": action, "payload": payload}


def _listing_body(tenant: str):
    return {"tenant_id": tenant, "crop_type": "wheat", "quantity_kg": 1, "price_per_kg_usd": 1}


_SINGLE_WRITER_ROUTES = [
    pytest.param(DELIVERY_PATH, "notification-agent", lambda t: _delivery_body(t), id="claim"),
    pytest.param(
        DELIVERY_PATH, "notification-agent", lambda t: _delivery_body(t, "report"), id="report"
    ),
    pytest.param(LISTING_PATH, "market-mcp", _listing_body, id="listing"),
]


@pytest.mark.parametrize(("path", "service", "body"), _SINGLE_WRITER_ROUTES)
def test_single_writer_route_refuses_a_body_tenant_the_caller_did_not_sign(
    client, path, service, body
):
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, path, "POST", service=service)}
    r = client.post(path, json=body(TENANT_B), headers=headers)
    assert r.status_code == 403, r.text
    assert not _reached_db(r), f"tenant B was reached with an assertion for A: {r.text}"


@pytest.mark.parametrize(("path", "service", "body"), _SINGLE_WRITER_ROUTES)
def test_single_writer_route_refuses_an_assertion_signed_for_the_other_route(
    client, path, service, body
):
    other = LISTING_PATH if path == DELIVERY_PATH else DELIVERY_PATH
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, other, "POST", service=service)}
    r = client.post(path, json=body(TENANT_A), headers=headers)
    assert r.status_code == 403, r.text
    assert not _reached_db(r), r.text


@pytest.mark.parametrize(("path", "service", "body"), _SINGLE_WRITER_ROUTES)
def test_single_writer_route_with_the_service_token_alone_is_401(client, path, service, body):
    r = client.post(path, json=body(TENANT_A), headers={"X-Agent-Token": TOKEN})
    assert r.status_code == 401, r.text
    assert not _reached_db(r), r.text


@pytest.mark.parametrize(("path", "service", "body"), _SINGLE_WRITER_ROUTES)
def test_single_writer_route_lets_its_own_caller_through_for_the_signed_tenant(
    client, path, service, body
):
    """Pins the platform-internal default allowlist for the two writers (ADR-0043): removing
    `notification-agent` or `market-mcp` from it turns this 503 into 403 caller_not_allowed."""
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, path, "POST", service=service)}
    r = client.post(path, json=body(TENANT_A), headers=headers)
    assert _reached_db(r), f"{service} with a valid assertion must reach the DB: {r.text}"


def test_platform_internal_default_callers_include_the_two_single_writers(monkeypatch):
    from api.service_token_auth import PLATFORM_INTERNAL

    monkeypatch.delenv("PLATFORM_INTERNAL_ALLOWED_CALLERS", raising=False)
    callers = PLATFORM_INTERNAL.allowed_callers()
    assert {"notification-agent", "market-mcp"} <= callers, callers


@pytest.mark.parametrize(
    "overrides",
    [{"quantity_kg": 0}, {"quantity_kg": -1}, {"price_per_kg_usd": 0}, {"quantity_kg": "nan"}],
)
def test_internal_listing_refuses_a_non_positive_or_non_finite_amount_before_the_db(
    client, overrides
):
    headers = {"X-Agent-Token": TOKEN, **_signed(TENANT_A, LISTING_PATH, "POST", "market-mcp")}
    r = client.post(LISTING_PATH, json={**_listing_body(TENANT_A), **overrides}, headers=headers)
    assert r.status_code == 422, r.text
    assert not _reached_db(r), r.text
