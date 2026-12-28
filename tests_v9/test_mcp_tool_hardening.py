"""MCP tool hardening: tenant identity, field ids, procurement approval, cache bounds.

Each test drives the real FastAPI apps (or the real tool functions) in-process;
only the upstream HTTP call / database connection is replaced.

* sentinel_hub_server: the raster tools must send the *token's* tenant to
  raster-service, refuse a different tenant in the arguments (403), and refuse a
  field_id that is not a plain identifier (422) instead of putting it in the path.
* market_server: the auto-approval threshold is server configuration, an order
  with an unpriced item is never auto-approved, and the REST write routes need
  ``market:write`` just like the MCP write tools.
* generic_context_server: echoed caller values are not verified/governing and
  the tenant comes from the token.
* weather/wofost/sentinel: the idempotency cache evicts expired and oldest
  entries instead of growing without bound.
* wofost_server: ``get_crop_parameters`` no longer serves invented parameters.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "services/mcp_servers"
SECRET = "x" * 40


def _load(name: str, path: Path):
    current = sys.modules.get(name)
    if current is not None:
        assert Path(getattr(current, "__file__", "")).resolve() == path.resolve()
        return current
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mcp_env(monkeypatch):
    """Container-equivalent import layout: both shared dirs under one package."""
    import shared

    monkeypatch.setattr(shared, "__path__", [str(ROOT / "shared"), str(MCP / "shared")])
    monkeypatch.syspath_prepend(str(MCP))
    oauth = _load("_live_mcp_oauth", MCP / "shared/oauth_middleware.py")
    monkeypatch.setitem(sys.modules, "shared.oauth_middleware", oauth)
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("SAHOOL_ENV", "development")
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("SAHOOL_ALLOW_HS256_IN_PROD", raising=False)
    return oauth


def _token(tenant: str = "tenant-a", scope: str = "satellite:read", **claims) -> str:
    import jwt

    payload = {
        "sub": "42",
        "tenant_id": tenant,
        "scope": scope,
        "iss": "sahool-auth",
        "aud": "sahool",
        "exp": int(time.time()) + 300,
    }
    payload.update(claims)
    return jwt.encode(payload, SECRET, algorithm="HS256")


def _auth(**kwargs) -> dict:
    return {"Authorization": "Bearer " + _token(**kwargs)}


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app, raise_server_exceptions=False)


# ── sentinel_hub_server: raster reads ───────────────────────────────────────


@pytest.fixture
def sentinel(mcp_env, monkeypatch):
    module = _load("_live_sentinel_hub_server", MCP / "sentinel_hub_server.py")
    monkeypatch.setattr(module, "IDEMPOTENCY_CACHE", {})
    calls: list[dict] = []

    async def fake_retry_request(method, url, **kwargs):
        import httpx

        calls.append({"url": url, **kwargs})
        if url.endswith("/indicator-grid"):
            body = {
                "real_data": True,
                "source": "cog",
                "stats": {"mean": 0.5},
                "date": "2026-01-01",
            }
        else:
            body = {"available": False, "points": []}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(module, "retry_request", fake_retry_request)
    return module, calls


@pytest.mark.parametrize("tool", ["read_indicator_observation", "analyze_field_change"])
def test_sentinel_rejects_argument_tenant_that_differs_from_token(sentinel, tool):
    module, calls = sentinel
    response = _client(module.app).post(
        "/v1/mcp/tools/call",
        json={"name": tool, "arguments": {"field_id": "field_01", "tenant_id": "tenant-b"}},
        headers=_auth(tenant="tenant-a"),
    )
    assert response.status_code == 403, response.text
    assert calls == []


def test_sentinel_sends_token_tenant_to_raster_service(sentinel):
    module, calls = sentinel
    client = _client(module.app)
    for arguments in (
        {"field_id": "field_01"},
        {"field_id": "field_01", "tenant_id": "tenant-a"},
    ):
        response = client.post(
            "/v1/mcp/tools/call",
            json={"name": "read_indicator_observation", "arguments": arguments},
            headers=_auth(tenant="tenant-a"),
        )
        assert response.status_code == 200, response.text
        payload = json.loads(response.json()["content"][0]["text"])
        assert payload["tenant_id"] == "tenant-a"
    assert [call["headers"]["X-Tenant-Id"] for call in calls] == ["tenant-a", "tenant-a"]


@pytest.mark.parametrize("tool", ["read_indicator_observation", "analyze_field_change"])
@pytest.mark.parametrize(
    "field_id", ["../../admin", "field_01/../x", "a?b=1", "f%2F..", "x" * 65, "field 01"]
)
def test_sentinel_rejects_field_id_that_is_not_an_identifier(sentinel, tool, field_id):
    module, calls = sentinel
    response = _client(module.app).post(
        "/v1/mcp/tools/call",
        json={"name": tool, "arguments": {"field_id": field_id, "tenant_id": "tenant-a"}},
        headers=_auth(tenant="tenant-a"),
    )
    assert response.status_code == 422, response.text
    assert calls == []


def test_sentinel_accepts_uuid_field_id(sentinel):
    module, calls = sentinel
    field_id = "3f2a9c1e-0b7d-4e5a-9c2f-1a2b3c4d5e6f"
    response = _client(module.app).post(
        "/v1/mcp/tools/call",
        json={"name": "read_indicator_observation", "arguments": {"field_id": field_id}},
        headers=_auth(tenant="tenant-a"),
    )
    assert response.status_code == 200, response.text
    assert calls[0]["url"].endswith(f"/v1/fields/{field_id}/indicator-grid")


@pytest.mark.parametrize(
    ("include_map", "map_status", "expected_status"),
    [(False, "assessed", 200), (True, "assessed", 200), (True, "not_assessable", 424)],
)
def test_sentinel_attaches_map_for_qualified_dates(
    sentinel, monkeypatch, include_map, map_status, expected_status
):
    import httpx
    import respx

    module, _ = sentinel
    base_url = "http://raster.test"
    monkeypatch.setattr(module, "RASTER_SERVICE_URL", base_url)
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "local-fixture")
    points = [
        {"date": "2026-03-01", "mean": 0.6, "cloud_pct": 5},
        {"date": "2026-03-08", "mean": 0.4, "cloud_pct": 4},
        {"date": "2026-03-20", "mean": 0.1, "cloud_pct": 75},
    ]
    dates = {"date_a": "2026-03-01", "date_b": "2026-03-08"}
    evidence = {
        "field_id": "field_01",
        "index": "ndvi",
        **dates,
        "status": map_status,
        "available": True,
        "real_data": True,
        "verdict_withheld": False,
        "direction": "lower_is_worse",
        "cloud_warning": False,
        "grid_identity": {
            "crs": "EPSG:32638",
            "geometry_revision": 9,
            "rows": 1,
            "cols": 2,
            "transform": [10, 0, 400000, 0, -10, 1600000],
        },
        "change_grid": [[-1, None]],
        "delta_grid": [[-0.2, None]],
        "valid_pixels": 1,
    }

    with respx.mock(assert_all_called=False) as raster:

        async def timeseries_request(method, url, **kwargs):
            assert url == f"{base_url}/v1/fields/field_01/timeseries"
            assert kwargs["headers"]["X-Tenant-Id"] == "tenant-a"
            return httpx.Response(200, json={"available": True, "points": points})

        monkeypatch.setattr(module, "retry_request", timeseries_request)
        mapping = raster.post(f"{base_url}/v1/fields/field_01/change").respond(json=evidence)
        response = _client(module.app).post(
            "/v1/mcp/tools/call",
            json={
                "name": "analyze_field_change",
                "arguments": {"field_id": "field_01", "include_map": include_map},
            },
            headers=_auth(),
        )

    assert response.status_code == expected_status, response.text
    assert mapping.call_count == int(include_map)
    if include_map:
        request = mapping.calls.last.request
        assert request.headers["X-Tenant-Id"] == "tenant-a"
        assert request.headers["X-Agent-Token"] == "local-fixture"
        assert json.loads(request.content) == {"index": "ndvi", "grid": 16, **dates}
    if expected_status == 200:
        payload = json.loads(response.json()["content"][0]["text"])
        assert payload["observations_used"] == 2
        assert payload["to"]["date"] == dates["date_b"]
        if include_map:
            evidence = payload["spatial_evidence"]
            assert evidence["common_valid_cells"] == 1
            assert evidence["inspection_points"] == [
                {"row": 0, "col": 0, "xy": [400005.0, 1599995.0], "delta": -0.2}
            ]
        else:
            assert "spatial_evidence" not in payload


def _change_call(module, monkeypatch, arguments):
    """Call analyze_field_change over two qualified dates; return the response and map route."""
    import httpx
    import respx

    base_url = "http://raster.test"
    monkeypatch.setattr(module, "RASTER_SERVICE_URL", base_url)
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "local-fixture")
    points = [
        {"date": "2026-03-01", "mean": 0.6, "cloud_pct": 5},
        {"date": "2026-03-08", "mean": 0.4, "cloud_pct": 4},
    ]

    async def timeseries_request(method, url, **kwargs):
        return httpx.Response(200, json={"available": True, "points": points})

    monkeypatch.setattr(module, "retry_request", timeseries_request)
    with respx.mock(assert_all_called=False) as raster:
        mapping = raster.post(f"{base_url}/v1/fields/field_01/change").respond(
            json={"status": "assessed"}
        )
        response = _client(module.app).post(
            "/v1/mcp/tools/call",
            json={
                "name": "analyze_field_change",
                "arguments": {"field_id": "field_01", **arguments},
            },
            headers=_auth(),
        )
    return response, mapping


# The map is fetched for the literal boolean true only. A caller that sends a truthy
# string or number gets the plain summary, not a map request it did not ask for in
# the schema's own type (lab c10-1961-v1, mutant X02).
@pytest.mark.parametrize("include_map", ["true", "false", 1, "yes", [True]])
def test_sentinel_fetches_the_map_only_for_boolean_true(sentinel, monkeypatch, include_map):
    module, _ = sentinel
    response, mapping = _change_call(module, monkeypatch, {"include_map": include_map})
    assert response.status_code == 200, response.text
    assert mapping.call_count == 0
    assert "spatial_evidence" not in json.loads(response.json()["content"][0]["text"])


# The day is the same and the image is not: the tool answers neither the old mean over the new
# map nor the reverse.
def test_sentinel_refuses_a_map_of_other_images_than_the_summary(sentinel, monkeypatch):
    import httpx
    import respx

    module, _ = sentinel
    monkeypatch.setattr(module, "RASTER_SERVICE_URL", "http://raster.test")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "local-fixture")
    points = [
        {"date": day, "mean": mean, "cloud_pct": 5, "scene_id": day, "source_uri": f"s3://{day}"}
        for day, mean in (("2026-03-01", 0.6), ("2026-03-08", 0.4))
    ]

    async def timeseries_request(method, url, **kwargs):
        return httpx.Response(200, json={"available": True, "points": points})

    monkeypatch.setattr(module, "retry_request", timeseries_request)
    evidence = {
        "field_id": "field_01",
        "index": "ndvi",
        "date_a": "2026-03-01",
        "date_b": "2026-03-08",
        "status": "assessed",
        "available": True,
        "real_data": True,
        "verdict_withheld": False,
        "direction": "lower_is_worse",
        "cloud_warning": False,
        "image_sha256": ["other", "images"],
    }
    with respx.mock as raster:
        raster.post("http://raster.test/v1/fields/field_01/change").respond(json=evidence)
        response = _client(module.app).post(
            "/v1/mcp/tools/call",
            json={
                "name": "analyze_field_change",
                "arguments": {"field_id": "field_01", "include_map": True},
            },
            headers=_auth(),
        )
    assert response.status_code == 424, response.text
    assert "images changed between" in response.text


# The mapped comparison is NDVI-only: any other index is refused before raster-service
# is asked for a map (mutant X04).
@pytest.mark.parametrize("index", ["evi", "lst"])
def test_sentinel_refuses_a_map_for_an_index_other_than_ndvi(sentinel, monkeypatch, index):
    module, _ = sentinel
    response, mapping = _change_call(module, monkeypatch, {"index": index, "include_map": True})
    assert response.status_code == 422, response.text
    assert mapping.call_count == 0


# A client learns the map option from the published schema (mutant X03).
def test_sentinel_publishes_include_map_as_an_off_by_default_boolean(sentinel):
    module, _ = sentinel
    response = _client(module.app).get("/v1/mcp/tools", headers=_auth())
    assert response.status_code == 200, response.text
    tools = {tool["name"]: tool for tool in response.json()["tools"]}
    option = tools["analyze_field_change"]["inputSchema"]["properties"]["include_map"]
    assert option == {"type": "boolean", "default": False}


# ── market_server: procurement approval and write scope ─────────────────────


class _FakeConn:
    def __init__(self):
        self.statements: list[tuple] = []

    async def fetchval(self, sql, *params):
        self.statements.append((sql, params))
        return "00000000-0000-0000-0000-0000000000aa"

    async def execute(self, sql, *params):
        self.statements.append((sql, params))


@pytest.fixture
def market(mcp_env, monkeypatch):
    module = _load("_hard_market_server", MCP / "market_server.py")
    monkeypatch.delenv("MARKET_AUTO_APPROVE_BELOW_USD", raising=False)
    conns: list[_FakeConn] = []

    @asynccontextmanager
    async def fake_tenant_connection(tenant_id):
        conn = _FakeConn()
        conns.append(conn)
        yield conn

    monkeypatch.setattr(module, "tenant_connection", fake_tenant_connection)
    # DW-02: listings are created by the platform; record what the server sends its owner.
    posted: list[dict] = []

    async def fake_platform_create_listing(body):
        posted.append(body)
        return {"listing_id": "00000000-0000-0000-0000-0000000000aa", "status": "active"}

    module._test_real_owner_call = module._platform_create_listing
    monkeypatch.setattr(module, "_platform_create_listing", fake_platform_create_listing)
    module._test_posted = posted
    return module, conns


def _listing_inserts(conn: _FakeConn) -> list[tuple]:
    return [(sql, p) for sql, p in conn.statements if "INSERT INTO market_sales_listings" in sql]


def _final_status(conn: _FakeConn) -> str:
    updates = [p for sql, p in conn.statements if sql.lstrip().startswith("UPDATE")]
    assert len(updates) == 1
    return updates[0][0]


async def _procure(module, items, **extra):
    return await module.tool_create_procurement({"tenant_id": "tenant-a", "items": items, **extra})


async def test_market_caller_cannot_raise_auto_approve_threshold(market):
    module, conns = market
    items = [{"product_name": "urea", "quantity": 10, "max_unit_price_usd": 1000}]
    result = await _procure(module, items, auto_approve_below_usd=10**12)
    assert result["status"] == "pending_approval" and result["auto_approved"] is False
    assert _final_status(conns[-1]) == "pending_approval"
    insert_params = conns[-1].statements[0][1]
    assert insert_params[-1] == 500.0  # threshold recorded is the server's, not the caller's


@pytest.mark.parametrize("price", [None, 0, -5, "NaN", "Infinity", float("nan")], ids=repr)
async def test_market_unpriced_item_is_never_auto_approved(market, price):
    module, conns = market
    item = {"product_name": "seed", "quantity": 1}
    if price is not None:
        item["max_unit_price_usd"] = price
    priced = {"product_name": "urea", "quantity": 1, "max_unit_price_usd": 1}
    result = await _procure(module, [priced, item])
    assert result["status"] == "pending_approval" and result["auto_approved"] is False
    assert _final_status(conns[-1]) == "pending_approval"


@pytest.mark.parametrize("price", [-5, 0, "NaN", "Infinity", float("inf"), "abc", None], ids=repr)
async def test_market_unusable_item_price_is_stored_as_unpriced_zero(market, price):
    """v229 stores max_unit_price_usd NOT NULL DEFAULT 0 CHECK (>= 0): an unusable price is kept as
    0 ("unpriced"), never NaN/inf, a negative that trips the CHECK, or a 500 on "abc"."""
    module, conns = market
    item = {"product_name": "seed", "quantity": 1}
    if price is not None:
        item["max_unit_price_usd"] = price
    result = await _procure(module, [item])
    assert result["status"] == "pending_approval"
    item_inserts = [p for sql, p in conns[-1].statements if "market_procurement_items" in sql]
    assert item_inserts and item_inserts[0][6] == 0.0, item_inserts


async def test_market_small_fully_priced_order_is_still_auto_approved(market):
    module, conns = market
    items = [{"product_name": "urea", "quantity": 2, "max_unit_price_usd": 10}]
    result = await _procure(module, items)
    assert result["status"] == "approved" and result["auto_approved"] is True
    assert _final_status(conns[-1]) == "approved"


async def test_market_threshold_comes_from_server_environment(market, monkeypatch):
    module, conns = market
    monkeypatch.setenv("MARKET_AUTO_APPROVE_BELOW_USD", "50")
    items = [{"product_name": "urea", "quantity": 10, "max_unit_price_usd": 10}]
    result = await _procure(module, items, auto_approve_below_usd=1000)
    assert result["status"] == "pending_approval"


# MCP-MARKET-SALES-NEGATIVE-VALUES-01: float() alone persisted negative/zero/NaN/inf values.
_NOT_POSITIVE_FINITE = [-5, 0, "NaN", "Infinity", "-inf", float("nan"), "abc", None, True]


async def _list_for_sale(module, **over):
    args = {"tenant_id": "tenant-a", "crop_type": "wheat", "quantity_kg": 100}
    args["price_per_kg_usd"] = 2.0
    args.update(over)
    return await module.tool_create_sales_listing(args)


@pytest.mark.parametrize("field", ["quantity_kg", "price_per_kg_usd"])
@pytest.mark.parametrize("value", _NOT_POSITIVE_FINITE, ids=repr)
async def test_market_sales_listing_refuses_non_positive_or_non_finite(market, field, value):
    from fastapi import HTTPException

    module, conns = market
    with pytest.raises(HTTPException) as caught:
        await _list_for_sale(module, **{field: value})
    assert caught.value.status_code == 422 and field in caught.value.detail
    assert conns == []  # refused before any connection or write


async def test_market_sales_listing_persists_validated_numbers(market):
    module, conns = market
    await _list_for_sale(module, quantity_kg="250.5", price_per_kg_usd="1.25")
    [body] = module._test_posted
    assert (body["quantity_kg"], body["price_per_kg_usd"]) == (250.5, 1.25)


async def test_market_listing_is_written_by_the_platform_not_this_server(market):
    """DW-02: no INSERT into market_sales_listings from the MCP server; the lot goes to the owner."""
    module, conns = market
    out = await _list_for_sale(module, harvest_lot_id="hl_0123456789abcdef")
    assert all(_listing_inserts(c) == [] for c in conns)
    [body] = module._test_posted
    assert body["harvest_lot_id"] == "hl_0123456789abcdef" and body["tenant_id"] == "tenant-a"
    assert out["status"] == "active" and out["harvest_lot_id"] == "hl_0123456789abcdef"


async def test_market_listing_passes_the_owners_refusal_through(market, monkeypatch):
    from fastapi import HTTPException

    module, _conns = market

    async def refuse(body):
        raise HTTPException(409, "over the lot's remainder")

    monkeypatch.setattr(module, "_platform_create_listing", refuse)
    with pytest.raises(HTTPException) as caught:
        await _list_for_sale(module, harvest_lot_id="hl_0123456789abcdef")
    assert caught.value.status_code == 409


async def test_market_listing_without_owner_credentials_is_503(market, monkeypatch):
    """The real owner call, with no token or key configured: refused before any request."""
    from fastapi import HTTPException

    module, _conns = market
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_KEY", raising=False)
    with pytest.raises(HTTPException) as caught:
        await module._test_real_owner_call({"tenant_id": "tenant-a"})
    assert caught.value.status_code == 503
    assert caught.value.detail == "market_listing_owner_credentials_missing"


@pytest.mark.parametrize("value", _NOT_POSITIVE_FINITE, ids=repr)
async def test_market_procurement_refuses_non_positive_or_non_finite_quantity(market, value):
    from fastapi import HTTPException

    module, conns = market
    items = [
        {"product_name": "urea", "quantity": 1, "max_unit_price_usd": 1},
        {"product_name": "seed", "quantity": value, "max_unit_price_usd": 1},
    ]
    with pytest.raises(HTTPException) as caught:
        await _procure(module, items)
    assert caught.value.status_code == 422 and "quantity" in caught.value.detail
    assert conns == []


@pytest.mark.parametrize(
    "path,body",
    [
        (
            "/v1/procurement",
            {"items": [{"product_name": "urea", "quantity": 1, "max_unit_price_usd": 1}]},
        ),
        ("/v1/sales", {"crop_type": "wheat", "quantity_kg": 10, "price_per_kg_usd": 1}),
    ],
)
def test_market_rest_writes_require_market_write(market, path, body):
    module, conns = market
    client = _client(module.app)
    denied = client.post(path, json=body, headers=_auth(scope="market:read"))
    assert denied.status_code == 403, denied.text
    assert conns == []
    allowed = client.post(path, json=body, headers=_auth(scope="market:read market:write"))
    assert allowed.status_code not in (401, 403), allowed.text
    reached = module._test_posted if path == "/v1/sales" else conns
    assert reached, "market:write caller should reach the write path"


# ── generic_context_server: echoed values ───────────────────────────────────


@pytest.fixture
def generic(mcp_env, monkeypatch):
    monkeypatch.setenv("MCP_SERVICE", "lab")
    return _load("_hard_generic_context_lab", MCP / "generic_context_server.py")


def test_generic_context_echo_is_not_verified_or_governing(generic):
    response = _client(generic.app).post(
        "/v1/mcp/tools/call",
        json={
            "name": "get_lab_context",
            "arguments": {"field_id": "f1", "tenant_id": "tenant-b", "soil_ec": 99.0},
        },
        headers=_auth(tenant="tenant-a", scope=generic.MCP_CONTEXT_SCOPE),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["verified"] is False
    assert body.get("governing", False) is False
    assert body["tenant_id"] == "tenant-a"


# ── idempotency cache bounds ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "module_name,scope,executor",
    [
        ("weather_server", "weather:read", "_execute"),
        ("wofost_server", "crop:read", "_execute"),
        ("sentinel_hub_server", "satellite:read", "_execute_tool"),
    ],
)
def test_idempotency_cache_is_bounded(mcp_env, monkeypatch, module_name, scope, executor):
    module = _load("_live_" + module_name, MCP / (module_name + ".py"))
    monkeypatch.setattr(module, "IDEMPOTENCY_CACHE", {})
    monkeypatch.setitem(
        module.idempotency_cache_put.__globals__, "IDEMPOTENCY_CACHE_MAX_ENTRIES", 3
    )
    calls = []

    async def execute(*args):
        calls.append(args)
        return {"content": [{"type": "text", "text": str(len(calls))}]}

    monkeypatch.setattr(module, executor, execute)
    client = _client(module.app)
    headers = _auth(scope=scope)
    for i in range(6):
        body = {"name": "probe", "arguments": {}, "request_id": f"r{i}"}
        assert client.post("/v1/mcp/tools/call", json=body, headers=headers).status_code == 200
    assert len(module.IDEMPOTENCY_CACHE) == 3
    # The newest key is still served from cache; the oldest was evicted.
    newest = {"name": "probe", "arguments": {}, "request_id": "r5"}
    client.post("/v1/mcp/tools/call", json=newest, headers=headers)
    assert len(calls) == 6
    oldest = {"name": "probe", "arguments": {}, "request_id": "r0"}
    client.post("/v1/mcp/tools/call", json=oldest, headers=headers)
    assert len(calls) == 7


def test_idempotency_cache_drops_expired_entries(mcp_env):
    oauth = mcp_env
    cache: dict = {}
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    oauth.idempotency_cache_put(cache, "a", 1, ttl_seconds=10, now=t0)
    assert oauth.idempotency_cache_get(cache, "a", now=t0 + timedelta(seconds=5)) == 1
    oauth.idempotency_cache_put(cache, "b", 2, ttl_seconds=10, now=t0 + timedelta(seconds=11))
    assert list(cache) == ["b"]
    assert oauth.idempotency_cache_get(cache, "b", now=t0 + timedelta(seconds=21)) is None
    assert cache == {}
    oauth.idempotency_cache_put(cache, None, 3, ttl_seconds=10)
    assert cache == {}


# ── wofost_server: no invented crop parameters ──────────────────────────────


@pytest.mark.parametrize("crop", ["wheat", "potato", "millet"])
def test_wofost_get_crop_parameters_serves_no_invented_values(mcp_env, monkeypatch, crop):
    module = _load("_live_wofost_server", MCP / "wofost_server.py")
    monkeypatch.setattr(module, "IDEMPOTENCY_CACHE", {})
    response = _client(module.app).post(
        "/v1/mcp/tools/call",
        json={"name": "get_crop_parameters", "arguments": {"crop": crop}, "request_id": "p"},
        headers=_auth(scope="crop:read"),
    )
    assert response.status_code == 501, response.text
    assert "tsum1" not in response.text.lower()
    assert module.IDEMPOTENCY_CACHE == {}


@pytest.mark.parametrize(
    "change",
    [{"index": "lst"}, {"field_id": "different"}, {"tenant_id": "different"}, {"real_data": 1}, {}],
)
def test_sentinel_preserves_observation_scope_and_quality(sentinel, monkeypatch, change):
    import httpx

    module, _ = sentinel

    async def observation(*args, **kwargs):
        return httpx.Response(
            200,
            json={
                "real_data": True,
                "quality": False,
                "quality_gate": "pass",
                "indicator_product": {"quality_gate_passed": False},
                "stats": {"mean": 0.4},
                **change,
            },
        )

    monkeypatch.setattr(module, "retry_request", observation)
    response = _client(module.app).post(
        "/v1/mcp/tools/call",
        json={"name": "read_indicator_observation", "arguments": {"field_id": "field_01"}},
        headers=_auth(),
    )
    if change:
        assert response.status_code == 424
    else:
        assert response.status_code == 200
        payload = json.loads(response.json()["content"][0]["text"])
        assert payload["quality_gate_passed"] is False
        assert payload["quality"] is False


@pytest.mark.parametrize(
    "conflict",
    [
        {"field_id": "other"},
        {"index": "lst"},
        {"tenant_id": "other"},
        {"source": "simulation"},
        {"real_data": False},
        {"estimated": True},
    ],
)
def test_sentinel_checks_embedded_product_scope(sentinel, conflict):
    from fastapi import HTTPException

    module, _ = sentinel
    data = {"real_data": True, "indicator_product": {"quality_gate_passed": True, **conflict}}
    with pytest.raises(HTTPException) as exc:
        module._observation_summary(data, "field_01", "tenant-a", "ndvi")
    assert exc.value.status_code == 424


@pytest.mark.parametrize("real_data", [1, "true", "yes", [True]])
def test_sentinel_refuses_truthy_real_data_before_reading_the_product(sentinel, real_data):
    """``real_data`` must be the boolean True, checked before the product is read.

    With a malformed product the refusal names the missing authoritative observation, not
    the product: a truthiness check would pass these values on to the product check
    (lab receipt c10-1961-v1, mutant X06).
    """
    from fastapi import HTTPException

    module, _ = sentinel
    data = {"real_data": real_data, "indicator_product": "not-a-dict"}
    with pytest.raises(HTTPException) as exc:
        module._observation_summary(data, "field_01", "tenant-a", "ndvi")
    assert exc.value.status_code == 424
    assert exc.value.detail == "authoritative raster observation unavailable"


def test_sentinel_top_level_quality_rejection_wins(sentinel):
    module, _ = sentinel
    data = {
        "real_data": True,
        "indicator_product": {"quality_gate_passed": True},
        "quality_gate_passed": False,
        "stats": {"mean": 0.3},
    }
    assert module._observation_summary(data, "field_01", "tenant-a", "ndvi") == (None, False, 0.3)
