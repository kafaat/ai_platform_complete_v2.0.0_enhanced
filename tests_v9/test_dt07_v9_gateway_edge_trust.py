"""DT-07 on the v9 gateway (owner decisions 2026-12-06: nginx is the edge; edge token).

* ``set_real_ip_from`` trusted X-Forwarded-For from every private range, recursively, so a
  private-address client rewrote ``$remote_addr`` from its own header, and that forged value
  was what nginx appended for the platform. v9's nginx is the edge: no range is trusted.
* The geo exemption covered 10.0.0.0/8 and 172.16.0.0/12, so LAN/container clients were never
  limited by nginx. Only the container's loopback remains (probes use unlimited locations).
* ``X-Sahool-Edge-Token`` proves nginx to the platform: dropped from client requests in
  ``proxy_params.conf`` and set only on locations that proxy to ``platform_backend``.

① static selection over the repository files; ② the real blocks in a real nginx (skipped
only without the binary).
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
CONF = ROOT / "nginx" / "nginx.v9.conf"
PARAMS = ROOT / "nginx" / "proxy_params.conf"
TOKEN_LINE = 'proxy_set_header X-Sahool-Edge-Token "${PLATFORM_EDGE_TOKEN}";'
CLEAR_LINE = 'proxy_set_header X-Sahool-Edge-Token "";'


def _conf() -> str:
    return CONF.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _block(conf: str, start: int) -> str:
    i = conf.index("{", start)
    depth = 0
    for j in range(i, len(conf)):
        depth += {"{": 1, "}": -1}.get(conf[j], 0)
        if depth == 0:
            return conf[start : j + 1]
    raise AssertionError("unbalanced braces")


def _locations(conf: str) -> list[str]:
    return [_block(conf, m.start()) for m in re.finditer(r"^\s*location\s+[^{]*\{", conf, re.M)]


# ── ① static ───────────────────────────────────────────────────────────────


def test_no_private_range_may_rewrite_the_client_address():
    code = _strip_comments(_conf())
    for directive in ("set_real_ip_from", "real_ip_header", "real_ip_recursive"):
        assert directive not in code, directive


def test_only_loopback_is_exempt_from_the_rate_limit():
    code = _strip_comments(_conf())
    geo = re.search(r"geo \$limit_req_exempt \{([^}]*)\}", code).group(1)
    exempt = {
        parts[0] for parts in (line.split() for line in geo.splitlines()) if len(parts) == 2
    } - {"default"}
    assert exempt == {"127.0.0.1", "::1"}, exempt


def test_health_probes_reach_locations_without_a_limit():
    code = _strip_comments(_conf())
    for path in ("/healthz", "= /nginx_status"):
        blocks = [b for b in _locations(code) if re.match(rf"\s*location\s+{re.escape(path)}\s", b)]
        assert blocks and all("limit_req" not in b for b in blocks), path


def test_client_edge_tokens_are_dropped_for_every_upstream():
    assert CLEAR_LINE in _strip_comments(PARAMS.read_text(encoding="utf-8"))


def test_the_edge_token_goes_to_the_platform_and_nowhere_else():
    platform, others, uncleared = 0, [], []
    for block in _locations(_strip_comments(_conf())):
        head = block.splitlines()[0]
        to_platform = "proxy_pass http://platform_backend" in block
        if to_platform:
            platform += 1
            assert TOKEN_LINE in block, head
            # After the include, so proxy_params cannot clear it again.
            assert block.index("proxy_params.conf") < block.index(TOKEN_LINE)
            continue
        if "PLATFORM_EDGE_TOKEN" in block:
            others.append(head)
        # Lab 1764-v2: /_auth_verify set its own headers without the include, so a client-sent
        # token reached auth. A location with no proxy_set_header inherits the http-level
        # include (which drops it); one that sets its own must include it or drop it itself.
        overrides = "proxy_set_header" in block and "proxy_params.conf" not in block
        if "proxy_pass" in block and overrides and CLEAR_LINE not in block:
            uncleared.append(head)
    assert platform == 12 and others == [] and uncleared == [], (platform, others, uncleared)


HELM_GATEWAY = ROOT / "helm" / "sahool" / "files" / "gateway"


def test_the_helm_gateway_drops_client_edge_tokens_on_every_route():
    """Review of #1764: deleting the drop on the Helm `/_auth_verify` (routes.conf) kept every
    test green. The Helm gateway has no http-level proxy_params include (its nginx.conf only
    includes upstreams.conf and routes.conf), so every proxying location must include
    proxy_params.conf (which drops the header) or drop it itself. Helm injects no token."""
    assert CLEAR_LINE in _strip_comments(
        (HELM_GATEWAY / "proxy_params.conf").read_text(encoding="utf-8")
    )
    nginx_conf = _strip_comments((HELM_GATEWAY / "nginx.conf").read_text(encoding="utf-8"))
    assert "proxy_set_header" not in nginx_conf  # nothing at http/server level to inherit
    routes = _strip_comments((HELM_GATEWAY / "routes.conf").read_text(encoding="utf-8"))
    assert "PLATFORM_EDGE_TOKEN" not in routes
    blocks = {b.strip().splitlines()[0]: b for b in _locations(routes)}
    verify = blocks.get("location = /_auth_verify {")
    assert verify is not None and "proxy_params.conf" not in verify
    assert CLEAR_LINE in verify, "/_auth_verify forwards a client-sent edge token to auth"
    uncleared = [
        head
        for head, block in blocks.items()
        if "proxy_pass" in block and "proxy_params.conf" not in block and CLEAR_LINE not in block
    ]
    assert len(blocks) >= 10 and uncleared == [], uncleared


# ── ② real nginx ───────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_ECHO = r"""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({k.lower(): self.headers.get_all(k) for k in self.headers.keys()}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx binary not installed")
def test_real_nginx_forwards_the_connection_address_and_its_own_token(tmp_path: Path) -> None:
    conf = _conf()
    m = re.search(r"geo \$limit_req_exempt \{", conf)
    head = conf[m.start() : conf.index("limit_req_status", m.start())]
    api = next(b for b in _locations(conf) if re.match(r"\s*location /api/v1/ \{", b))
    secret = "s" * 48
    api = api.replace("${PLATFORM_EDGE_TOKEN}", secret).replace(
        "/etc/nginx/proxy_params.conf", str(tmp_path / "proxy_params.conf")
    )
    (tmp_path / "proxy_params.conf").write_text(
        PARAMS.read_text(encoding="utf-8"), encoding="utf-8"
    )
    port, plat, other = _free_port(), _free_port(), _free_port()
    nginx_conf = tmp_path / "nginx.conf"
    nginx_conf.write_text(
        f"""
daemon off; master_process off; pid {tmp_path}/nginx.pid; error_log {tmp_path}/error.log warn;
events {{ worker_connections 64; }}
http {{
    access_log off;
    client_body_temp_path {tmp_path}/cb; proxy_temp_path {tmp_path}/px;
    fastcgi_temp_path {tmp_path}/fc; uwsgi_temp_path {tmp_path}/uw; scgi_temp_path {tmp_path}/sc;
    {head}
    limit_req_zone $rate_limit_key zone=api_limit:1m rate=6000r/m;
    upstream platform_backend {{ server 127.0.0.1:{plat}; }}
    server {{
        listen 127.0.0.1:{port};
        {api}
        location /other/ {{ proxy_pass http://127.0.0.1:{other}/; include {tmp_path}/proxy_params.conf; }}
    }}
}}
""",
        encoding="utf-8",
    )
    check = subprocess.run(
        ["nginx", "-t", "-p", str(tmp_path), "-c", str(nginx_conf)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert check.returncode == 0, check.stderr
    import sys

    echoes = [subprocess.Popen([sys.executable, "-c", _ECHO, str(p)]) for p in (plat, other)]
    proc = subprocess.Popen(["nginx", "-p", str(tmp_path), "-c", str(nginx_conf)])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def seen(path: str) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            headers={"X-Forwarded-For": "203.0.113.7", "X-Sahool-Edge-Token": "forged" * 8},
        )
        for _ in range(60):
            try:
                with opener.open(req, timeout=5) as r:
                    return json.loads(r.read())
            except OSError:
                time.sleep(0.1)
        raise AssertionError(f"no answer for {path}")

    try:
        got = seen("/api/v1/fields")
        # The connection address is appended as is; the client's value is not adopted.
        assert got["x-forwarded-for"] == ["203.0.113.7, 127.0.0.1"]
        assert got["x-real-ip"] == ["127.0.0.1"]
        # Exactly nginx's own token reaches the platform; the client's copy does not.
        assert got["x-sahool-edge-token"] == [secret]
        other_got = seen("/other/x")
        assert "x-sahool-edge-token" not in other_got
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        for e in echoes:
            e.terminate()
            e.wait(timeout=10)


def test_session_check_has_an_exact_platform_upgrade_without_query_credentials():
    routes = [
        (CONF, "platform_backend"),
        (HELM_GATEWAY / "routes.conf", "sahool_platform"),
        (ROOT / "frontend" / "nginx.conf", "frontend_platform"),
    ]
    for path, upstream in routes:
        code = _strip_comments(path.read_text(encoding="utf-8"))
        blocks = [
            b
            for b in _locations(code)
            if b.strip().startswith("location = /api/v1/notifications/ws {")
        ]
        assert len(blocks) == 1, path
        block = blocks[0]
        for directive in (
            f"proxy_pass http://{upstream};",
            "proxy_set_header Upgrade $http_upgrade;",
            'proxy_set_header Connection "upgrade";',
            "proxy_next_upstream off;",
            "access_log off;",
            'if ($args != "") { return 400; }',
            "if ($http_upgrade !~* ^websocket$) { return 426; }",
        ):
            assert directive in block, (path, directive)
