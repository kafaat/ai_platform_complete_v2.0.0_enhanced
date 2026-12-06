"""Runtime defects the live deep test (2026-12-06) reproduced, pinned at their source.

Each case fails on main 33e7022c and passes with the fix:

* DT-02 — the secret guard did not read assignments in a committed ``gpu-build.vars``.
* DT-03 — ``GET /v1/auth/me`` raised KeyError (500) for a valid token without ``email``.
* DT-04 — ``POST /v1/auth/logout`` raised AttributeError (500) for a JSON body that is not
  an object.
* DT-05 — market-mcp price history passed the string ``"90 days"`` to ``$2::interval``
  (500 on every call).
* DT-06 — non-UUID path ids reached ``uuid.UUID`` / ``$1::uuid`` (500) in the platform
  command store and in market-mcp supplier/procurement reads.
* DT-07 — the platform rate limit keyed on the left-most ``X-Forwarded-For`` element,
  which the client writes.
* DT-21 — the route-auth matrix reported ``POST /api/v1/edge/sync`` unprotected because it
  did not know ``edge_sync_actor``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path, extra_paths: tuple[Path, ...] = ()):
    for p in (ROOT, *extra_paths):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ── DT-07 ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def rate_key():
    return _load("_dt_forwarded_client", ROOT / "shared/security/forwarded_client.py")


def test_default_trusted_ranges_are_exactly_the_private_and_cgnat_ranges(rate_key):
    # Lab 1764-v2: a mutant dropping 100.64.0.0/10 (Railway's CGNAT hop) or fc00::/7 survived.
    assert set(rate_key.DEFAULT_TRUSTED_PROXY_CIDRS) == {
        "127.0.0.0/8",
        "::1/128",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
        "100.64.0.0/10",
    }
    parsed = {str(n) for n in rate_key.parse_trusted_networks("default")}
    assert {"100.64.0.0/10", "fc00::/7"} <= parsed


def test_forged_left_most_xff_cannot_select_the_rate_bucket(rate_key):
    gateway = "172.18.0.5"  # the platform's direct peer: nginx on the compose network
    honest = rate_key.resolve_rate_client(gateway, ["198.51.100.9"])
    forged_a = rate_key.resolve_rate_client(gateway, ["203.0.113.7, 198.51.100.9"])
    forged_b = rate_key.resolve_rate_client(gateway, ["203.0.113.8, 198.51.100.9"])
    assert honest == forged_a == forged_b == "198.51.100.9"


def test_xff_is_ignored_unless_the_peer_is_a_trusted_proxy(rate_key):
    assert rate_key.resolve_rate_client("198.51.100.20", ["203.0.113.7"]) == "198.51.100.20"


def test_trusted_hops_on_the_right_are_skipped(rate_key):
    key = rate_key.resolve_rate_client("10.0.0.2", ["203.0.113.7, 198.51.100.9, 10.0.0.3"])
    assert key == "198.51.100.9"


def test_lan_clients_behind_the_gateway_keep_separate_buckets(rate_key):
    gateway = "172.18.0.5"
    a = rate_key.resolve_rate_client(gateway, ["192.168.1.10"])
    b = rate_key.resolve_rate_client(gateway, ["192.168.1.11"])
    assert (a, b) == ("192.168.1.10", "192.168.1.11")
    assert rate_key.resolve_rate_client(gateway, ["192.168.1.10, 10.0.0.3"]) == "192.168.1.10"
    assert rate_key.resolve_rate_client(gateway, []) == gateway


def test_private_client_behind_the_proxy_cannot_choose_its_key(rate_key):
    """Owner probe on 0baf6ee5: with every private range trusted, a client at 10.0.0.77 behind a
    proxy at 10.0.0.10 is skipped as a proxy and its forged element becomes the key."""
    proxy, client = "10.0.0.10", "10.0.0.77"
    chains = [[f"{spoof}, {client}"] for spoof in ("203.0.113.7", "203.0.113.8")]
    # The hole, kept visible: range trust alone lets the forged element through.
    assert [rate_key.resolve_rate_client(proxy, c) for c in chains] == [
        "203.0.113.7",
        "203.0.113.8",
    ]
    # Exact proxy trust closes it.
    exact = rate_key.parse_trusted_networks("10.0.0.10/32")
    assert {rate_key.resolve_rate_client(proxy, c, trusted=exact) for c in chains} == {client}
    # So does an exact hop count, with the default ranges (what the v9 stack sets).
    assert {rate_key.resolve_rate_client(proxy, c, hops=1) for c in chains} == {client}


def test_hop_count_reads_exactly_that_many_places_from_the_right(rate_key):
    gw = "172.18.0.5"
    assert rate_key.resolve_rate_client(gw, ["203.0.113.7, 198.51.100.9"], hops=1) == "198.51.100.9"
    assert rate_key.resolve_rate_client(gw, ["192.168.1.10"], hops=1) == "192.168.1.10"
    chain = ["203.0.113.7, 198.51.100.9, 10.0.0.3"]
    assert rate_key.resolve_rate_client(gw, chain, hops=2) == "198.51.100.9"
    assert rate_key.resolve_rate_client(gw, [], hops=1) == gw  # nothing appended
    assert rate_key.resolve_rate_client(gw, ["198.51.100.9"], hops=2) == gw  # too few hops
    assert rate_key.resolve_rate_client(gw, ["203.0.113.7, junk"], hops=1) == gw
    # An untrusted peer still never gets its XFF read.
    assert rate_key.resolve_rate_client("198.51.100.20", ["203.0.113.7"], hops=1) == (
        "198.51.100.20"
    )


@pytest.mark.parametrize("value", ["0", "-1", "one", "1.5"])
def test_an_invalid_hop_count_stops_the_service(rate_key, value):
    with pytest.raises(ValueError, match="PLATFORM_TRUSTED_PROXY_HOPS"):
        rate_key.parse_trusted_hops(value)


def test_garbage_in_the_chain_falls_back_to_the_peer(rate_key):
    assert rate_key.resolve_rate_client("10.0.0.2", ["198.51.100.9, not-an-ip"]) == "10.0.0.2"


def test_an_invalid_trust_list_stops_the_service(rate_key):
    with pytest.raises(ValueError, match="PLATFORM_TRUSTED_PROXY_CIDRS"):
        rate_key.parse_trusted_networks("10.0.0.0/8, bogus")


def _function(tree, name):
    import ast

    kinds = (ast.FunctionDef, ast.AsyncFunctionDef)
    return next(n for n in ast.walk(tree) if isinstance(n, kinds) and n.name == name)


def test_platform_middleware_uses_the_trusted_resolver():
    """Read as code, not text: a call left only in a comment or a constant return fails."""
    import ast

    tree = ast.parse((ROOT / "services/sahool-platform/api/main.py").read_text(encoding="utf-8"))
    imported = {
        a.asname or a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module == "shared.security.forwarded_client"
        for a in n.names
        if a.name == "rate_client_key"
    }
    assert imported == {"rate_client_key"}
    key_fn = _function(tree, "_rate_client_key")
    returns = [n for n in ast.walk(key_fn) if isinstance(n, ast.Return)]
    assert len(returns) == 1
    call = returns[0].value
    assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    assert call.func.id == "rate_client_key"
    assert [a.id for a in call.args if isinstance(a, ast.Name)] == [key_fn.args.args[0].arg]
    middleware = _function(tree, "rate_limit_middleware")
    assert any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_rate_client_key"
        for n in ast.walk(middleware)
    ), "the middleware must key on _rate_client_key"


class _Peer:
    def __init__(self, host):
        self.host = host


class _XffRequest:
    def __init__(self, peer, *xff):
        self.client = _Peer(peer) if peer else None
        self.headers = _Headers()
        self._xff = list(xff)
        if xff:
            self.headers["x-forwarded-for"] = ", ".join(xff)
        self.edge: list[str] = [_EDGE]
        self.headers.getlist = lambda key: (
            list(self._xff)
            if key == "x-forwarded-for"
            else list(self.edge)
            if key == "x-sahool-edge-token"
            else []
        )


_EDGE = "e" * 40


def test_rate_client_key_reads_the_request_peer_and_every_xff_header(rate_key, monkeypatch):
    monkeypatch.setattr(rate_key, "RESOLVER_ENABLED", True)
    monkeypatch.setattr(rate_key, "EDGE_TOKEN", _EDGE)
    monkeypatch.setattr(rate_key, "TRUSTED_HOPS", None)
    assert rate_key.rate_client_key(_XffRequest("172.18.0.5", "203.0.113.7, 198.51.100.9")) == (
        "198.51.100.9"
    )
    # Two XFF header lines are one chain; the right-most untrusted element wins.
    assert rate_key.rate_client_key(_XffRequest("172.18.0.5", "203.0.113.7", "198.51.100.9")) == (
        "198.51.100.9"
    )
    assert rate_key.rate_client_key(_XffRequest("198.51.100.20", "203.0.113.7")) == "198.51.100.20"
    assert rate_key.rate_client_key(_XffRequest(None, "198.51.100.9")) == rate_key.UNKNOWN


@pytest.mark.parametrize(
    "edge", [[], ["wrong-" + "x" * 40], [_EDGE, _EDGE], [""], [_EDGE[:-1]]], ids=str
)
def test_only_the_edge_token_lets_a_caller_name_the_client(rate_key, monkeypatch, edge):
    """Owner review: TTS, vegetation and others reach sahool-platform:8000 directly on the
    internal network. Without exactly one matching edge token, XFF is not read at all."""
    monkeypatch.setattr(rate_key, "RESOLVER_ENABLED", True)
    monkeypatch.setattr(rate_key, "EDGE_TOKEN", _EDGE)
    monkeypatch.setattr(rate_key, "TRUSTED_HOPS", 1)
    req = _XffRequest("172.18.0.9", "203.0.113.7")
    req.edge = edge
    assert rate_key.rate_client_key(req) == "172.18.0.9"
    req.edge = [_EDGE]
    assert rate_key.rate_client_key(req) == "203.0.113.7"


def test_an_unconfigured_edge_token_never_attests(rate_key):
    assert not rate_key.edge_attested([""], None)
    assert not rate_key.edge_attested(["", ""], None)
    assert not rate_key.edge_attested([""], "")


def test_edge_mode_without_a_usable_secret_stops_the_service(rate_key):
    with pytest.raises(ValueError, match="PLATFORM_EDGE_TOKEN is required"):
        rate_key.parse_edge_token("  ", required=True)
    with pytest.raises(ValueError, match="at least 32") as exc:
        rate_key.parse_edge_token("short-secret-value", required=True)
    assert "short-secret-value" not in str(exc.value)
    assert rate_key.parse_edge_token(None, required=False) is None


def test_without_the_variable_the_previous_key_is_kept(rate_key, monkeypatch):
    """Owner decision 2026-12-06 (lab 1764-v1): on Railway the resolver would key on a Railway
    edge node, so it is opt-in. Unset keeps the old, forgeable key: that gap stays open."""
    monkeypatch.setattr(rate_key, "RESOLVER_ENABLED", False)
    req = _XffRequest("172.18.0.5", "203.0.113.7, 198.51.100.9")
    assert rate_key.rate_client_key(req) == "203.0.113.7"
    no_xff = _XffRequest("172.18.0.5")
    no_xff.headers["x-real-ip"] = "198.51.100.30"
    assert rate_key.rate_client_key(no_xff) == "198.51.100.30"
    assert rate_key.rate_client_key(_XffRequest("172.18.0.5")) == "172.18.0.5"


def test_the_variable_switches_the_resolver_on(monkeypatch):
    monkeypatch.setenv("PLATFORM_EDGE_TOKEN", _EDGE)
    for value, enabled in ((None, False), ("", False), ("default", True), ("none", True)):
        if value is None:
            monkeypatch.delenv("PLATFORM_TRUSTED_PROXY_CIDRS", raising=False)
        else:
            monkeypatch.setenv("PLATFORM_TRUSTED_PROXY_CIDRS", value)
        mod = _load("_dt_forwarded_client_env", ROOT / "shared/security/forwarded_client.py")
        assert mod.RESOLVER_ENABLED is enabled, value
    assert mod.TRUSTED_NETWORKS == ()
    monkeypatch.setenv("PLATFORM_TRUSTED_PROXY_CIDRS", "default")
    mod = _load("_dt_forwarded_client_env", ROOT / "shared/security/forwarded_client.py")
    assert mod.TRUSTED_NETWORKS == mod.parse_trusted_networks(None)


def test_edge_mode_refuses_to_import_without_the_secret(monkeypatch):
    monkeypatch.setenv("PLATFORM_TRUSTED_PROXY_CIDRS", "default")
    monkeypatch.delenv("PLATFORM_EDGE_TOKEN", raising=False)
    with pytest.raises(ValueError, match="PLATFORM_EDGE_TOKEN is required"):
        _load("_dt_forwarded_client_noedge", ROOT / "shared/security/forwarded_client.py")


def test_the_v9_stack_turns_the_resolver_on_for_the_platform():
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = compose["services"]["sahool-platform"]["environment"]
    assert env["PLATFORM_TRUSTED_PROXY_CIDRS"] == "${PLATFORM_TRUSTED_PROXY_CIDRS:-default}"
    assert env["PLATFORM_TRUSTED_PROXY_HOPS"] == "${PLATFORM_TRUSTED_PROXY_HOPS:-1}"
    ports = compose["services"]["sahool-platform"].get("ports")
    assert not ports, "the platform port stays internal"
    required = "${PLATFORM_EDGE_TOKEN:?"
    assert env["PLATFORM_EDGE_TOKEN"].startswith(required)
    nginx = compose["services"]["sahool-nginx"]["environment"]
    assert nginx["PLATFORM_EDGE_TOKEN"].startswith(required)
    assert "PLATFORM_EDGE_TOKEN" in nginx["NGINX_ENVSUBST_FILTER"].split("|")
    # request.client must be the TCP peer: uvicorn must not rewrite it from XFF.
    dockerfile = (ROOT / "services/sahool-platform/Dockerfile").read_text(encoding="utf-8")
    for flag in ("--proxy-headers", "--forwarded-allow-ips"):
        assert flag not in dockerfile
    assert "FORWARDED_ALLOW_IPS" not in env


# ── DT-03 / DT-04 ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def auth_session():
    from tests_v9.service_module import load_service_main

    main = load_service_main("services/auth", required_attrs=("get_current_user",))
    import importlib

    return main, importlib.import_module("routers.session")


def test_me_reports_missing_descriptive_claims_as_null(auth_session):
    _, session = auth_session
    token_without_email = {"sub": "u-1", "role": "farmer", "tenant_id": "t-1"}
    out = asyncio.run(session.me(token_without_email))
    assert out == {
        "sub": "u-1",
        "email": None,
        "role": "farmer",
        "full_name": None,
        "tenant_id": "t-1",
    }


def test_me_refuses_a_token_without_identity_claims(auth_session):
    _, session = auth_session
    with pytest.raises(HTTPException) as exc:
        asyncio.run(session.me({"sub": "u-1", "email": "a@example.com"}))
    assert exc.value.status_code == 401


class _Headers(dict):
    def getlist(self, key):
        value = self.get(key)
        return [value] if value is not None else []


class _JsonRequest:
    def __init__(self, body):
        self._body = body
        self.client = type("C", (), {"host": "127.0.0.1"})()
        self.headers = _Headers()

    async def json(self):
        return self._body


@pytest.mark.parametrize("body", ["x", ["refresh_token"], None, 7])
def test_logout_with_a_non_object_json_body_still_logs_out(auth_session, monkeypatch, body):
    main, session = auth_session
    revoked, audited = [], []

    async def revoke(rt):
        revoked.append(rt)

    async def audit(*args, **_kw):
        audited.append(args[0])

    monkeypatch.setattr(main, "revoke_refresh_token", revoke)
    monkeypatch.setattr(main, "audit_log", audit)
    monkeypatch.setattr(main, "clear_tile_auth_cookie", lambda *_a, **_k: None)
    out = asyncio.run(session.logout(_JsonRequest(body), object(), None))
    assert out == {"message": "تم تسجيل الخروج بنجاح"}
    assert revoked == [] and audited == ["logout"]


def test_logout_still_revokes_a_refresh_token_in_an_object_body(auth_session, monkeypatch):
    main, session = auth_session
    revoked = []

    async def revoke(rt):
        revoked.append(rt)

    async def audit(*_a, **_k):
        return None

    monkeypatch.setattr(main, "revoke_refresh_token", revoke)
    monkeypatch.setattr(main, "audit_log", audit)
    monkeypatch.setattr(main, "clear_tile_auth_cookie", lambda *_a, **_k: None)
    asyncio.run(session.logout(_JsonRequest({"refresh_token": "rt-1"}), object(), None))
    assert revoked == ["rt-1"]


# ── DT-05 / DT-06 (market-mcp) ─────────────────────────────────────────────


@pytest.fixture(scope="module")
def market():
    """market_server resolves `shared.oauth_middleware` from services/mcp_servers/shared (the
    container merge), so that `shared` must win over the repository's for the import, and
    both sys.path and the `shared*` modules are restored afterwards."""
    mcp_dir = ROOT / "services/mcp_servers"
    path_before = list(sys.path)
    shared_before = {
        k: v for k, v in sys.modules.items() if k == "shared" or k.startswith("shared.")
    }
    for k in shared_before:
        sys.modules.pop(k, None)
    for p in (str(ROOT), str(mcp_dir)):
        if p in sys.path:
            sys.path.remove(p)
        sys.path.insert(0, p)
    try:
        yield _load("_dt_market_server", mcp_dir / "market_server.py")
    finally:
        sys.path[:] = path_before
        for k in [k for k in sys.modules if k == "shared" or k.startswith("shared.")]:
            sys.modules.pop(k, None)
        sys.modules.update(shared_before)


class _Conn:
    def __init__(self, calls):
        self.calls = calls

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", sql, args))
        return []

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql, args))
        return None


def _recording_connection(calls):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def tenant_connection(_tenant):
        yield _Conn(calls)

    return tenant_connection


def test_price_history_binds_the_interval_as_a_timedelta(market, monkeypatch):
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    out = asyncio.run(market.tool_price_history({"category": "fertilizer", "tenant_id": "t"}))
    assert out["days"] == 90 and out["history"] == []
    ((_kind, sql, args),) = calls
    assert "$2::interval" in sql
    assert args == ("fertilizer", timedelta(days=90))


@pytest.mark.parametrize(
    "days",
    ["abc", 7.5, True, 0, -3, None, "7.5", float("inf"), 1e999, -10_000_000_000, "²", "³0"],
)
def test_price_history_rejects_a_non_integer_window(market, monkeypatch, days):
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(market.tool_price_history({"category": "x", "days": days}))
    assert exc.value.status_code == 422
    assert calls == []


def test_price_history_accepts_an_integer_string_and_caps_the_window(market, monkeypatch):
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    assert asyncio.run(market.tool_price_history({"category": "x", "days": "30"}))["days"] == 30
    assert asyncio.run(market.tool_price_history({"category": "x", "days": 9999}))["days"] == 365


def test_non_uuid_supplier_is_not_found_without_a_query(market, monkeypatch):
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    out = asyncio.run(market.tool_get_supplier({"supplier_id": "deeptest", "tenant_id": "t"}))
    assert out == {"supplier": None, "products": []}
    assert calls == []


def test_non_uuid_procurement_order_is_404_without_a_query(market, monkeypatch):
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(market.tool_get_procurement_status({"order_id": "deeptest"}))
    assert exc.value.status_code == 404
    assert calls == []


_U = "8c2f1d4e-7b3a-4c5d-9e8f-0a1b2c3d4e5f"


@pytest.mark.parametrize("spelling", ["{" + _U + "}", "urn:uuid:" + _U, _U.upper()])
def test_market_ids_are_bound_in_canonical_form(market, monkeypatch, spelling):
    # uuid.UUID accepts these spellings; asyncpg's $1::uuid rejects the first two (DataError).
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    asyncio.run(market.tool_get_supplier({"supplier_id": spelling, "tenant_id": "t"}))
    with pytest.raises(HTTPException):
        asyncio.run(market.tool_get_procurement_status({"order_id": spelling}))
    asyncio.run(market.tool_search_products({"supplier_id": spelling, "tenant_id": "t"}))
    bound = [args[0] for _kind, sql, args in calls if "::uuid" in sql]
    assert bound and all(b == _U for b in bound), bound


def test_non_uuid_supplier_filter_returns_no_products_without_a_query(market, monkeypatch):
    calls: list = []
    monkeypatch.setattr(market, "tenant_connection", _recording_connection(calls))
    out = asyncio.run(market.tool_search_products({"supplier_id": "deeptest", "tenant_id": "t"}))
    assert out == {"products": [], "count": 0} and calls == []


# ── DT-06 (platform command store) ─────────────────────────────────────────


def test_command_store_get_returns_none_for_a_non_uuid_id():
    mod = _load(
        "_dt_command_store",
        ROOT / "services/sahool-platform/api/command_store.py",
        (ROOT / "services/sahool-platform",),
    )

    class _Unreachable:
        def acquire(self):
            raise AssertionError("a non-UUID id must not reach the database")

    store = mod.CommandStore(_Unreachable())
    assert asyncio.run(store.get("deeptest")) is None


# ── DT-02 ──────────────────────────────────────────────────────────────────


def _guard_repo(tmp_path: Path, name: str, content: str) -> subprocess.CompletedProcess:
    repo = tmp_path / "repo"
    (repo / "scripts/ci").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/ci/jwt_secret_configuration_guard.py", repo / "scripts/ci")
    (repo / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    return subprocess.run(
        [sys.executable, "scripts/ci/jwt_secret_configuration_guard.py"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@pytest.mark.parametrize("name", ["gpu-build.vars", "deploy.cfg", "secrets"])
def test_secret_guard_reads_assignments_in_config_files(tmp_path, name):
    run = _guard_repo(tmp_path, name, "JWT_SECRET=k3P9vQ2mZx7rT4wL8nB6\n")
    assert run.returncode != 0, run.stdout
    assert "JWT_SECRET" in (run.stdout + run.stderr)


@pytest.mark.parametrize("name", [".env.sample", ".env.template", "deploy.vars.dist", "notes.txt"])
def test_secret_guard_leaves_templates_and_prose_alone(tmp_path, name):
    run = _guard_repo(tmp_path, name, "JWT_SECRET=changeme-your-secret-here\n")
    assert run.returncode == 0, run.stdout + run.stderr


def test_secret_guard_still_accepts_references(tmp_path):
    run = _guard_repo(tmp_path, "gpu-build.vars", "JWT_SECRET=${JWT_SECRET}\n")
    assert run.returncode == 0, run.stdout + run.stderr


# ── DT-21 ──────────────────────────────────────────────────────────────────


def test_route_auth_matrix_counts_edge_sync_actor_as_user_auth():
    mod = _load("_dt_route_auth_matrix", ROOT / "scripts/ci/gen_route_auth_matrix.py")

    def edge_sync_actor():  # the real dependency's name is what the tool matches on
        return None

    dep = type("D", (), {"call": edge_sync_actor, "dependencies": []})()
    route = type(
        "R",
        (),
        {
            "methods": {"POST"},
            "path": "/api/v1/edge/sync",
            "dependant": type("T", (), {"call": None, "dependencies": [dep]})(),
        },
    )()
    app = type("A", (), {"routes": [route]})()
    assert mod.collect_rows(app) == [("POST", "/api/v1/edge/sync", "user-auth")]
