"""DT-12 / DT-13 (live deep test 2026-12-06) on the v9 gateway (``nginx/nginx.v9.conf``).

* DT-13 — four service-root routes were unreachable through the gateway: the prefix blocks
  rewrite the advisor and AgriAI prefixes to versioned routes and the indicators prefix to Platform, so ``/healthz/ai-provider``, ``/healthz``, ``/health`` and ``/metrics``
  answered 404. Exact aliases now reach the service root.
* DT-12 — when the auth service answers an ``auth_request`` subrequest with 503, nginx
  itself returned 500 (refused, but reported as a server bug). An nginx-generated 500 on the
  443 server is now a 503 with ``Retry-After``; an upstream 500 still passes through.

① static selection over the repository file (runs everywhere);
② the literal locations in a real nginx with stub upstreams (skipped only without nginx).
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_CONF = Path(__file__).resolve().parents[1] / "nginx" / "nginx.v9.conf"

#: public path → (upstream, path the upstream must receive)
ALIASES = {
    "/api/ai-agronomist/healthz/ai-provider": ("ai_agronomist_backend", "/healthz/ai-provider"),
    "/api/agriai/healthz": ("agriai_backend", "/healthz"),
    "/api/indicators/health": ("indicators_backend", "/health"),
    "/api/indicators/metrics": ("indicators_backend", "/metrics"),
}
GUARDED = {"/api/ai-agronomist/healthz/ai-provider", "/api/indicators/metrics"}


def _conf() -> str:
    return _CONF.read_text(encoding="utf-8")


def _block(conf: str, start: int) -> tuple[str, int]:
    i = conf.index("{", start)
    depth = 0
    for j in range(i, len(conf)):
        if conf[j] == "{":
            depth += 1
        elif conf[j] == "}":
            depth -= 1
            if depth == 0:
                return conf[start : j + 1], j + 1
    raise AssertionError(f"unbalanced braces at {start}")


def _locations(conf: str) -> list[tuple[str, str, str]]:
    out = []
    for m in re.finditer(r"^\s*location\s+(=|\^~|~\*|~)?\s*(\S+)\s*\{", conf, re.M):
        text, _ = _block(conf, m.start())
        out.append((m.group(1) or "", m.group(2), text))
    return out


def _exact(conf: str, uri: str) -> str | None:
    for mod, pat, text in _locations(conf):
        if mod == "=" and pat == uri:
            return text
    return None


def _tls_server(conf: str) -> str:
    m = re.search(r"server\s*\{\s*listen 443 ssl", conf)
    assert m, "443 server not found"
    text, _ = _block(conf, m.start())
    return text


# ── ① static ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("public", sorted(ALIASES))
def test_alias_is_an_exact_location_that_reaches_the_service_root(public):
    upstream, path = ALIASES[public]
    text = _exact(_conf(), public)
    assert text, f"no exact location for {public}"
    assert re.search(rf"proxy_pass\s+http://{upstream}{re.escape(path)};", text), text
    assert ("auth_request /_auth_verify;" in _uncommented(text)) == (public in GUARDED), text


def test_tls_server_reports_an_auth_outage_as_503():
    # Comments are stripped: a commented-out directive must not satisfy the check (lab M8).
    server = _uncommented(_tls_server(_conf()))
    assert "error_page 500 = @gateway_dependency_unavailable;" in _strip_locations(server)
    named = re.search(r"location @gateway_dependency_unavailable\s*\{[^}]*\}", server)
    assert named and "return 503" in named.group(0) and "Retry-After" in named.group(0)
    assert (
        "proxy_intercept_errors on"
        not in server.split("location @spa_fallback")[0].split("error_page 500")[0]
    ), "an upstream 500 must not be intercepted before the SPA block"


def _strip_locations(server: str) -> str:
    out, pos = [], 0
    for m in re.finditer(r"^\s*location\s+[^{]*\{", server, re.M):
        if m.start() < pos:
            continue
        out.append(server[pos : m.start()])
        _, pos = _block(server, m.start())
    out.append(server[pos:])
    return "".join(out)


def test_no_server_wide_error_interception_on_the_tls_server():
    # Lab 1765-v1 mutant K4: a server-level ``proxy_intercept_errors on`` turned every upstream
    # 500 into the gateway's 503 and dropped the service's body; the real-nginx harness below
    # copies locations only, so nothing caught it.
    server_level = "\n".join(
        line.split("#", 1)[0] for line in _strip_locations(_tls_server(_conf())).splitlines()
    )
    assert "proxy_intercept_errors on" not in server_level


@pytest.mark.parametrize(
    "selector",
    sorted(ALIASES) + ["/api/ai-agronomist/", "/api/agriai/", "/api/indicators/", "/api/agent/"],
)
def test_upstream_500_is_not_intercepted_on_service_locations(selector):
    blocks = [text for _, pat, text in _locations(_tls_server(_conf())) if pat == selector]
    assert blocks, selector
    for text in blocks:
        assert "proxy_intercept_errors on" not in text, selector


def _uncommented(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def test_no_auth_location_defines_an_error_page_that_drops_the_503_mapping():
    # nginx inherits error_page from the server only when a location defines none. An
    # auth_request location with its own error_page would answer an auth outage with nginx's
    # 500 again (audit, measured with real nginx 1.24). It must map 500 itself or define none.
    offenders = [
        f"{mod} {pat}".strip()
        for mod, pat, text in _locations(_tls_server(_conf()))
        if "auth_request" in _uncommented(text)
        and "error_page" in _uncommented(text)
        and "error_page 500 = @gateway_dependency_unavailable;" not in _uncommented(text)
    ]
    assert offenders == []


def test_only_an_nginx_500_reaches_the_503_page_and_auth_refusals_pass_through():
    # Lab 1765-v4 mutant N5e: an auth_request location that also mapped 500 passed the test
    # above while adding ``error_page 401 403 =503 @gateway_dependency_unavailable;``, and on
    # nginx 1.27.5 auth refusals there became 503. On the TLS server (server level and every
    # location), the 503 page may be the target of code 500 alone, and no error_page may
    # remap 401 or 403.
    server = _tls_server(_conf())
    server_level = server
    for _mod, _pat, text in _locations(server):
        server_level = server_level.replace(text, "", 1)
    blocks = [("server", _uncommented(server_level))]
    blocks += [
        (f"{mod} {pat}".strip(), _uncommented(text)) for mod, pat, text in _locations(server)
    ]
    offenders = []
    for where, body in blocks:
        for directive in re.findall(r"error_page\s+([^;]+);", body):
            words = directive.split()
            codes = [w for w in words if w.isdigit()]
            if "@gateway_dependency_unavailable" in words and codes != ["500"]:
                offenders.append((where, directive))
            if {"401", "403"} & set(codes):
                offenders.append((where, directive))
    assert offenders == []


def test_no_location_on_the_tls_server_intercepts_upstream_errors():
    # Lab 1765-v2 mutant K14: ``proxy_intercept_errors on`` inside the platform /api/v1/
    # location survived the per-selector test above. DT-12 rewrites only nginx's own 5xx
    # (``error_page`` without interception), so no API location may turn interception on.
    # The one exception is the SPA root: it intercepts the frontend's 404 to serve
    # index.html, and is allowed only while that is its sole error_page.
    hits = {}
    for mod, pat, text in _locations(_tls_server(_conf())):
        body = _uncommented(text)
        if re.search(r"proxy_intercept_errors\s+on\s*;", body):
            hits[f"{mod} {pat}".strip()] = re.findall(r"error_page\s+[^;]+;", body)
    assert hits == {"/": ["error_page 404 = @spa_fallback;"]}


def test_agriai_health_alias_keeps_its_network_allowlist():
    # Lab 1765-v1 mutant K10: without auth_request, the allowlist is this location's only
    # control; removing it answered a public client with 200.
    text = _exact(_conf(), "/api/agriai/healthz")
    assert text and "auth_request" not in text
    prefix = next(t for m, p, t in _locations(_conf()) if m == "" and p == "/api/agriai/")
    allow = re.search(r"allow 127\.0\.0\.1;.*?deny all;", text)
    assert allow, text
    assert allow.group(0) in prefix, "the alias must allow exactly what /api/agriai/ allows"

    # Lab 1765-v2 mutant K15: a leading ``allow all;`` kept the sequence above present while
    # widening it. nginx applies the first matching rule, so the whole ordered list must match.
    def access_rules(block: str) -> list[str]:
        return re.findall(r"\b((?:allow|deny)\s+[^;]+);", _uncommented(block))

    assert access_rules(text) == access_rules(prefix)
    assert access_rules(text)[-1] == "deny all"
    assert "allow all" not in access_rules(text)


def test_gateway_503_location_repeats_every_server_security_header():
    # Hospital review of #1765: the 503 location's own add_header (Retry-After) stopped the
    # server-level security headers being inherited, so the 503 carried no HSTS/CSP/XFO/nosniff.
    def headers(block: str) -> dict[str, str]:
        return {
            m.group(1): " ".join(m.group(2).split())
            for m in re.finditer(r"add_header\s+(\S+)\s+(.+?)\s+always;", _uncommented(block))
        }

    server = headers(_strip_locations(_tls_server(_conf())))
    location = next(
        t for _, p, t in _locations(_tls_server(_conf())) if p == "@gateway_dependency_unavailable"
    )
    assert server, "no server-level security headers found"
    assert {k: v for k, v in headers(location).items() if k in server} == server
    assert headers(location).get("Retry-After") == "5"


def test_indicators_metrics_alias_is_no_wider_than_root_metrics():
    # Lab 1765-ci: the alias enforced auth_request only, so any valid JWT from any address read
    # the indicators Prometheus output, while root /metrics (same backend) admits only internal
    # addresses. The alias keeps auth and must carry the root block's exact allowlist.
    def access_rules(block: str) -> list[str]:
        return re.findall(r"\b((?:allow|deny)\s+[^;]+);", _uncommented(block))

    alias = _exact(_conf(), "/api/indicators/metrics")
    root = next(t for m, p, t in _locations(_tls_server(_conf())) if m == "" and p == "/metrics")
    assert alias and "auth_request /_auth_verify;" in _uncommented(alias)
    assert "proxy_pass http://indicators_backend/metrics;" in root
    assert access_rules(alias) == access_rules(root)
    assert access_rules(alias)[-1] == "deny all"


# ── ② real nginx ───────────────────────────────────────────────────────────


def _free_ports(count: int) -> list[int]:
    """Different ports: all are held until the last is chosen. One given twice puts two of the
    harness's servers behind one listener, and the first of them answers for both (a 503)."""
    with contextlib.ExitStack() as held:
        sockets = [held.enter_context(socket.socket()) for _ in range(count)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in sockets]


_UPSTREAMS = (
    "ai_agronomist_backend",
    "agriai_backend",
    "supervisor_backend",
    "indicators_backend",
    "platform_backend",
    "scout_ingest_backend",
)


def _real_conf(tmp: Path, port: int, ports: dict[str, int], auth_port: int) -> str:
    conf = _conf()
    m = re.search(r"map\s+\$request_uri\s+\$season_canonical_path\s*\{", conf)
    assert m
    season_map, _ = _block(conf, m.start())
    # The locations the harness needs, by selector. Each must be found exactly once: a
    # missing one would make the real run measure less than it claims, and a duplicate
    # would make nginx -t fail. Other locations in the file do not affect this check, and
    # the kept blocks stay in file order.
    prefixes = ("/api/ai-agronomist/", "/api/agriai/", "/api/indicators/")
    exact = {*ALIASES, "/_auth_verify"}
    named = ("^/api/v1/seasons/[^/]+/accept$", "@gateway_dependency_unavailable")
    required = exact | set(prefixes) | set(named)
    wanted, seen = [], []
    for mod, pat, text in _locations(conf):
        if (mod == "=" and pat in exact) or (mod == "" and pat in prefixes) or pat in named:
            wanted.append(text)
            seen.append(pat)
    assert set(seen) == required, sorted(required - set(seen))
    assert len(seen) == len(set(seen)), sorted(p for p in set(seen) if seen.count(p) > 1)
    body = "\n".join(wanted).replace("/etc/nginx/proxy_params.conf", str(tmp / "proxy_params.conf"))
    body = re.sub(r"\$\{[A-Z_]+\}", "stub-token", body)
    # Carry any server-level interception into the harness, so the real run sees it too (K4).
    server_level = _strip_locations(_tls_server(conf))
    server_directives = "\n".join(
        line.split("#", 1)[0].strip()
        for line in server_level.splitlines()
        if line.split("#", 1)[0]
        .strip()
        .startswith(("proxy_intercept_errors", "error_page", "set $fwd_auth "))
    )
    upstreams = "\n".join(
        f"upstream {name} {{ server 127.0.0.1:{p}; }}" for name, p in ports.items()
    )
    servers = "\n".join(
        f'server {{ listen 127.0.0.1:{p}; location ~ boom {{ return 500 "upstream-500"; }} '
        f'location / {{ return 200 "{name} $request_uri"; }} }}'
        for name, p in ports.items()
        if name != "supervisor_backend"
    )
    return f"""
daemon off;
master_process off;
pid {tmp}/nginx.pid;
error_log {tmp}/error.log warn;
events {{ worker_connections 64; }}
http {{
    access_log off;
    client_body_temp_path {tmp}/cb; proxy_temp_path {tmp}/px;
    fastcgi_temp_path {tmp}/fc; uwsgi_temp_path {tmp}/uw; scgi_temp_path {tmp}/sc;
    limit_req_zone $binary_remote_addr zone=api_limit:1m rate=600000r/m;
    limit_req_zone $binary_remote_addr zone=agent_limit:1m rate=6000r/m;
    {season_map}
    {upstreams}
    upstream auth_backend {{ server 127.0.0.1:{auth_port}; }}
    {servers}
    server {{
        listen 127.0.0.1:{ports["supervisor_backend"]};
        location ~ ^/v1/agriai/(simulate|plan)$ {{
            add_header X-Test-Saw-Authorization $http_authorization;
            add_header X-Test-Saw-Agent-Token $http_x_agent_token;
            add_header X-Test-Saw-Tenant $http_x_tenant_id;
            add_header X-Test-Saw-User $http_x_user_id;
            add_header X-Test-Saw-Cookie $http_cookie;
            return 200 "supervisor_backend $request_method $request_uri";
        }}
        location / {{ return 404; }}
    }}
    server {{
        listen 127.0.0.1:{auth_port};
        # The auth stub answers what the test asks for through the real auth subrequest.
        location = /v1/auth/verify {{
            if ($http_x_test_auth = "401") {{ return 401; }}
            if ($http_x_test_auth = "403") {{ return 403; }}
            if ($http_x_test_auth = "503") {{ return 503; }}
            return 200;
        }}
        location / {{ return 503; }}
    }}
    server {{
        listen 127.0.0.1:{port};
        {server_directives}
        location = /_auth_edge_sign {{ internal; proxy_pass http://127.0.0.1:{auth_port}/; }}
        {body}
    }}
}}
"""


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx binary not installed")
def test_real_nginx_serves_aliases_and_maps_auth_outage_to_503(tmp_path: Path) -> None:
    (tmp_path / "proxy_params.conf").write_text(
        (_CONF.parent / "proxy_params.conf").read_text(encoding="utf-8"), encoding="utf-8"
    )
    port, auth_port, *upstream_ports = _free_ports(2 + len(_UPSTREAMS))
    ports = dict(zip(_UPSTREAMS, upstream_ports, strict=True))
    conf_path = tmp_path / "nginx.conf"
    conf_path.write_text(_real_conf(tmp_path, port, ports, auth_port), encoding="utf-8")
    check = subprocess.run(
        ["nginx", "-t", "-p", str(tmp_path), "-c", str(conf_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert check.returncode == 0, check.stderr
    proc = subprocess.Popen(
        ["nginx", "-p", str(tmp_path), "-c", str(conf_path)],
        stdout=subprocess.DEVNULL,
        # Not a pipe nobody reads: a full pipe buffer would block nginx mid-test.
        stderr=subprocess.DEVNULL,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(
        path: str, headers: dict | None = None, *, data: bytes | None = None
    ) -> tuple[int, str, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=data, headers=headers or {}
        )
        for _ in range(50):
            try:
                with opener.open(req, timeout=5) as r:
                    return r.status, r.read().decode().strip(), dict(r.headers)
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode().strip(), dict(e.headers)
            except urllib.error.URLError:
                time.sleep(0.1)
        raise AssertionError(f"nginx did not answer on {port}")

    try:
        for public, (upstream, path) in ALIASES.items():
            assert call(public)[:2] == (200, f"{upstream} {path}"), public
        # The prefix blocks are unchanged for everything else.
        assert call("/api/ai-agronomist/query")[1] == "ai_agronomist_backend /v1/query"
        assert call("/api/indicators/dashboard")[1] == (
            "platform_backend /api/v1/indicators/dashboard"
        )
        # AgriAI forwards the original subject and authenticated bearer to the supervisor.
        scope = "?field_id=field-a&farm_id=farm-a"
        caller_headers = {
            "Authorization": "Bearer lab-user",
            "X-Agent-Token": "client-owned",
            "X-Tenant-Id": "client-tenant",
            "X-User-Id": "client-user",
        }
        for operation in ("simulate", "plan"):
            path = f"/api/agriai/{operation}{scope}"
            status, body, headers = call(path, caller_headers, data=b"{}")
            assert (status, body) == (200, f"supervisor_backend POST /v1/agriai/{operation}{scope}")
            assert headers.get("X-Test-Saw-Authorization") == "Bearer lab-user"
            for name in ("X-Test-Saw-Agent-Token", "X-Test-Saw-Tenant", "X-Test-Saw-User"):
                assert name not in headers
            for code in (401, 403):
                assert call(path, {"X-Test-Auth": str(code)}, data=b"{}")[0] == code
            status, body, headers = call(path, {"X-Test-Auth": "503"}, data=b"{}")
            assert status == 503
            assert json.loads(body) == {"detail": "gateway_dependency_unavailable"}
            assert headers.get("Retry-After") == "5"
        _, _, headers = call(
            f"/api/agriai/plan{scope}", {"Cookie": "sahool_at=lab-session"}, data=b"{}"
        )
        assert headers.get("X-Test-Saw-Authorization") == "Bearer lab-session"
        assert "X-Test-Saw-Cookie" not in headers
        assert call(f"/api/agriai/plan{scope}", data=b"x" * (1024 * 1024 + 1))[0] == 413
        for internal in ("recommend", "replay/verify", "metrics"):
            assert call(f"/api/agriai/{internal}{scope}", data=b"{}")[0] == 404

        # DT-12: auth service 503 ⇒ client 503 with a retry hint, not 500.
        status, body, headers = call("/api/v1/seasons/s1/accept")
        assert status == 503, body
        assert json.loads(body) == {"detail": "gateway_dependency_unavailable"}
        assert headers.get("Retry-After") == "5"
        # The 503 keeps the server's security headers (its own add_header stops inheritance).
        for name in (
            "Strict-Transport-Security",
            "Content-Security-Policy",
            "X-Frame-Options",
            "X-Content-Type-Options",
        ):
            assert headers.get(name), name
        # Only an auth outage becomes 503: a real 401/403 from auth reaches the client as is.
        for code in (401, 403):
            assert call("/api/ai-agronomist/query", {"X-Test-Auth": str(code)})[0] == code
        # Every guarded alias asks auth: a refused login is refused there too (lab M6).
        for public in sorted(GUARDED):
            assert call(public, {"X-Test-Auth": "401"})[0] == 401, public
        # An upstream 500 is the upstream's answer and passes through unchanged, also behind
        # auth_request (lab 1765-v1, K4).
        assert call("/api/indicators/boom")[:2] == (500, "upstream-500")
        assert call("/api/ai-agronomist/boom")[:2] == (500, "upstream-500")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
