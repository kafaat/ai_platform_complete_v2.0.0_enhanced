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


def test_garbage_in_the_chain_falls_back_to_the_peer(rate_key):
    assert rate_key.resolve_rate_client("10.0.0.2", ["198.51.100.9, not-an-ip"]) == "10.0.0.2"


def test_an_invalid_trust_list_stops_the_service(rate_key):
    with pytest.raises(ValueError, match="PLATFORM_TRUSTED_PROXY_CIDRS"):
        rate_key.parse_trusted_networks("10.0.0.0/8, bogus")


def test_platform_middleware_uses_the_trusted_resolver():
    src = (ROOT / "services/sahool-platform/api/main.py").read_text(encoding="utf-8")
    body = src[src.index("def _rate_client_key") :].split("\ndef ", 1)[0]
    assert "rate_client_key(request)" in body
    assert 'split(",")[0]' not in body, "left-most XFF element is client-controlled"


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


@pytest.mark.parametrize("days", ["abc", 7.5, True, 0, -3, None, "7.5"])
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
