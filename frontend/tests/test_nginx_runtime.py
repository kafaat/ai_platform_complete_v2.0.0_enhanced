"""Exercise the serving nginx config with real DNS and HTTP, without the stack.

CI: python3 frontend/tests/test_nginx_runtime.py --docker
Local equivalent: ... --nginx /path/to/nginx (>= 1.27.3, auth_request enabled).
Only listener addresses, service ports and filesystem paths are adapted. URI,
auth, redirect and resolver timing directives are the production configuration.
Missing tooling is an error, never a skipped/green test.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import http.server
import json
import os
import re
import socket
import socketserver
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1]
SERVICES = {
    "sahool-rag-retrieval": 8000,
    "sahool-tts-service": 8000,
    "sahool-ai-agronomist": 8000,
    "sahool-auth": 8000,
    "sahool-raster-service": 8001,
    "sahool-vegetation-analysis": 8000,
    "sahool-remote-sensing-workspace-bff": 8185,
    "sahool-platform": 8000,
    "sahool-supervisor-agent": 8000,
    "sahool-guardrails-engine": 8000,
    "sahool-notification-agent": 8123,
    "sahool-scout-ingest": 8000,
    "sahool-field-management": 8000,
}


class DNSHandler(socketserver.BaseRequestHandler):
    def handle(self):
        packet, sock = self.request
        offset, labels = 12, []
        while packet[offset]:
            size = packet[offset]
            labels.append(packet[offset + 1 : offset + 1 + size].decode())
            offset += size + 1
        end = offset + 5  # zero byte, qtype, qclass
        host = ".".join(labels)
        kind = struct.unpack("!H", packet[offset + 1 : offset + 3])[0]
        with self.server.lock:
            address = self.server.records.get(host)
        answer = b""
        if address and kind == 1:
            answer = struct.pack("!HHHIH", 0xC00C, 1, 1, 1, 4)
            answer += socket.inet_aton(address)
        header = packet[:2] + struct.pack(
            "!HHHHH", 0x8180 if address else 0x8183, 1, bool(answer), 0, 0
        )
        sock.sendto(header + packet[12:end] + answer, self.client_address)


class DNSFixture(socketserver.UDPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), DNSHandler)
        self.records = {}
        self.lock = threading.Lock()

    def replace(self, records):
        with self.lock:
            self.records = records.copy()


class BackendHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        size = int(self.headers.get("Content-Length", "0"))
        request = {
            "service": self.server.service,
            "instance": self.server.instance,
            "method": self.command,
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": self.rfile.read(size).decode(),
        }
        with self.server.lock:
            self.server.requests.append(request)
        if self.server.service == "sahool-auth" and self.path == "/v1/auth/verify":
            allowed = self.headers.get("Authorization") == "Bearer fixture-valid-token"
            self.send_response(204 if allowed else 401)
            if allowed:
                self.send_header("X-Tenant-ID", "verified-tenant")
                self.send_header("X-User-ID", "verified-user")
                self.send_header("X-User-Role", "farmer")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.server.service == "sahool-auth" and self.path == "/v1/auth/edge-sign":
            allowed = self.headers.get("Authorization") == "Bearer fixture-valid-token"
            self.send_response(204 if allowed else 401)
            if allowed:
                self.send_header("X-Tenant-ID", "verified-tenant")
                self.send_header("X-User-ID", "verified-user")
                self.send_header("X-Roles", "reviewer")
                self.send_header("X-Edge-Timestamp", "1700000000")
                self.send_header("X-Edge-Attestation", "fixture-attestation")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.endswith("/redirect"):
            target = self.path.removesuffix("redirect") + "destination"
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://{self.server.service}:{self.server.server_port}{target}",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(request).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


class Backend(http.server.ThreadingHTTPServer):
    def __init__(self, service, address="127.0.0.1", port=0, instance="original"):
        super().__init__((address, port), BackendHandler)
        self.service, self.instance = service, instance
        self.requests, self.lock = [], threading.Lock()

    def snapshot(self):
        with self.lock:
            return list(self.requests)


def serve(server, cleanup):
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    cleanup.callback(stop)
    return server


class RuntimeContract(unittest.TestCase):
    command = None
    config = FRONTEND / "nginx.conf"

    def request(self, path, headers=None, method="GET", body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def eventually(self, predicate, description):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.assertIsNone(self.process.poll(), self.log.read_text())
            try:
                if predicate():
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        self.fail(f"Timed out: {description}\n{self.log.read_text()[-6000:]}")

    def test_cold_start_routing_auth_and_dns_recovery(self):
        with contextlib.ExitStack() as cleanup:
            directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            (directory / "logs").mkdir()
            dns = serve(DNSFixture(), cleanup)
            backends = {name: serve(Backend(name), cleanup) for name in SERVICES}
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                self.port = listener.getsockname()[1]
            assets = directory / "html"
            assets.mkdir()
            (assets / "index.html").write_text("frontend fixture shell")
            conf = self.config.read_text()
            conf = conf.replace("127.0.0.11", f"127.0.0.1:{dns.server_address[1]}")
            conf = conf.replace("listen 8080;", f"listen 127.0.0.1:{self.port};")
            conf = conf.replace("listen [::]:8080;", "")
            conf = conf.replace("/usr/share/nginx/html", str(assets))
            for name, port in SERVICES.items():
                conf = conf.replace(f"{name}:{port}", f"{name}:{backends[name].server_port}")
            (directory / "frontend.conf").write_text(conf)
            self.log = directory / "error.log"
            main = directory / "nginx.conf"
            main.write_text(
                ("user root;\n" if os.geteuid() == 0 else "") + "daemon off;\nmaster_process off;\n"
                f"pid {directory}/nginx.pid;\n"
                f"error_log {self.log} notice;\n"
                "events { worker_connections 128; }\n"
                "http {\n"
                f"access_log {directory}/access.log;\n"
                f"client_body_temp_path {directory}/client;\n"
                f"proxy_temp_path {directory}/proxy;\n"
                f"fastcgi_temp_path {directory}/fastcgi;\n"
                f"uwsgi_temp_path {directory}/uwsgi;\n"
                f"scgi_temp_path {directory}/scgi;\n"
                f"include {directory}/frontend.conf;\n}}\n"
            )
            command = self.command(directory) + ["-p", str(directory), "-c", str(main)]
            validation = subprocess.run(
                command + ["-t"], capture_output=True, text=True, timeout=30
            )
            self.assertEqual(validation.returncode, 0, validation.stdout + validation.stderr)
            output = cleanup.enter_context((directory / "process.log").open("w+"))
            self.process = subprocess.Popen(command, stdout=output, stderr=output)

            def stop_nginx():
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)

            cleanup.callback(stop_nginx)
            self.eventually(lambda: self.request("/healthz")[0] == 200, "local liveness")
            original_pid = self.process.pid
            self.assertEqual(self.request("/")[2], b"frontend fixture shell")
            self.assertEqual(self.request("/fields/example")[2], b"frontend fixture shell")
            # Inspect real shell responses after try_files internally redirects
            # to /index.html. Text-only config checks miss add_header inheritance.
            for path, allow_media in (
                ("/", False),
                ("/index.html", False),
                ("/chat", False),
                ("/realtime-unsafe", False),
                ("/realtime/%2e%2e%2fchat", False),
                ("/realtime", False),
                ("/realtime?session=123", False),
                ("/realtime/field?session=123", False),
            ):
                with self.subTest(document_headers=path):
                    status, document_headers, body = self.request(path)
                    self.assertEqual((status, body), (200, b"frontend fixture shell"))
                    document_headers = {
                        key.lower(): value for key, value in document_headers.items()
                    }
                    grant = "(self)" if allow_media else "()"
                    self.assertEqual(
                        document_headers.get("permissions-policy"),
                        f"geolocation=(self), camera={grant}, microphone={grant}",
                    )
                    self.assertEqual(document_headers.get("x-content-type-options"), "nosniff")
                    self.assertEqual(document_headers.get("x-frame-options"), "SAMEORIGIN")
                    self.assertEqual(
                        document_headers.get("cross-origin-opener-policy"), "same-origin"
                    )
                    self.assertEqual(
                        document_headers.get("cross-origin-resource-policy"), "same-origin"
                    )
                    self.assertEqual(
                        document_headers.get("referrer-policy"), "strict-origin-when-cross-origin"
                    )
                    self.assertIn("no-store", document_headers.get("cache-control", ""))
                    # S6: HSTS on the shell (the edge terminates TLS for this origin).
                    self.assertEqual(
                        document_headers.get("strict-transport-security"),
                        "max-age=63072000; includeSubDomains",
                    )
            for path in ("/runtime-identity", "/api/agent/health", "/auth/login"):
                with self.subTest(missing_backend=path):
                    self.assertEqual(self.request(path)[0], 502)
            # Gateway readiness is the gateway's own (FRONTEND-READYZ-IMPERSONATES-
            # PLATFORM-READINESS-01): ready with no backend resolvable at all.
            status, response_headers, body = self.request("/readyz")
            self.assertEqual(status, 200)
            self.assertEqual(response_headers["Content-Type"], "application/json")
            self.assertEqual(json.loads(body), {"status": "ready", "component": "frontend-gateway"})
            # ...and not ready when the SPA shell it serves is gone.
            shell = assets / "index.html"
            shell.rename(assets / "index.html.away")
            status, _, body = self.request("/readyz")
            self.assertEqual((status, json.loads(body)["status"]), (503, "not_ready"))
            (assets / "index.html.away").rename(shell)
            self.assertEqual(self.request("/readyz")[0], 200)

            records = dict.fromkeys(SERVICES, "127.0.0.1")
            dns.replace(records)
            self.eventually(
                lambda: self.request("/runtime-identity")[0] == 200, "late platform DNS"
            )
            self.eventually(
                lambda: self.request("/api/agent/health")[0] == 200, "late supervisor DNS"
            )
            headers = {
                "Authorization": "Bearer fixture-valid-token",
                "X-Tenant-Id": "spoofed-tenant",
                "X-User-Id": "spoofed-user",
                "X-Agent-Token": "spoofed-agent",
                # GATEWAY-COOKIE-FORWARD-01: a browser sends its cookies on every request.
                # No upstream reads them, so none may receive them.
                "Cookie": "theme=dark; sahool_rt=fixture-refresh",
            }
            routes = [
                ("/api/rag/search", "sahool-rag-retrieval", "/v1/search"),
                ("/tts/synthesize", "sahool-tts-service", "/v1/tts/synthesize"),
                ("/api/ai-agronomist/chat", "sahool-ai-agronomist", "/v1/chat"),
                ("/api/raster/v1/tiles/1/2/3.png", "sahool-raster-service", "/v1/tiles/1/2/3.png"),
                ("/api/vegetation/v1/indices", "sahool-vegetation-analysis", "/v1/indices"),
                (
                    "/api/remote-sensing-workspace/fields",
                    "sahool-remote-sensing-workspace-bff",
                    "/fields",
                ),
                ("/api/indicators/fields", "sahool-platform", "/api/v1/indicators/fields"),
                ("/api/weather/forecast", "sahool-platform", "/api/v1/weather/forecast"),
                ("/api/agent/health", "sahool-supervisor-agent", "/health"),
                ("/api/agent/chat", "sahool-supervisor-agent", "/v1/agent/chat"),
                ("/api/guardrails/validate", "sahool-guardrails-engine", "/validate"),
                ("/api/segmentation/segment", "sahool-platform", "/api/segmentation/segment"),
                ("/api/fields/a%20b", "sahool-platform", "/api/fields/a%20b"),
                ("/auth/login", "sahool-auth", "/v1/auth/login"),
                ("/auth/auth/register", "sahool-auth", "/v1/auth/register"),
                ("/ws/notifications", "sahool-notification-agent", "/ws/notifications"),
                ("/runtime-identity", "sahool-platform", "/runtime-identity"),
            ]
            query = "?field=a%2Fb&day=1&day=2"
            for path, service, target in routes:
                with self.subTest(route=path):
                    self.eventually(
                        lambda p=path: self.request(p, headers)[0] == 200,
                        f"late DNS for {service}",
                    )
                    status, _, body = self.request(path + query, headers)
                    self.assertEqual(status, 200)
                    data = json.loads(body)
                    self.assertEqual((data["service"], data["path"]), (service, target + query))
                    self.assertEqual(data["headers"]["host"], "127.0.0.1")
                    self.assertNotIn("cookie", data["headers"], f"{path} forwards the Cookie")
                    if service in {
                        "sahool-rag-retrieval",
                        "sahool-tts-service",
                        "sahool-ai-agronomist",
                        "sahool-raster-service",
                        "sahool-remote-sensing-workspace-bff",
                    }:
                        self.assertEqual(data["headers"]["x-tenant-id"], "verified-tenant")
                    if service == "sahool-ai-agronomist":
                        self.assertEqual(data["headers"]["x-user-id"], "verified-user")
                        self.assertNotIn("x-agent-token", data["headers"])

            for prefix, service, diagnostic in (
                ("ai-agronomist", "sahool-ai-agronomist", "readyz"),
                ("ai-agronomist", "sahool-ai-agronomist", "metrics"),
                ("ai-agronomist", "sahool-ai-agronomist", "healthz/ai-provider"),
                ("rag", "sahool-rag-retrieval", "readyz"),
                ("rag", "sahool-rag-retrieval", "metrics"),
            ):
                path = f"/api/{prefix}/{diagnostic}"
                with self.subTest(diagnostic=path):
                    self.assertEqual(self.request(path)[0], 401)
                    status, _, body = self.request(path, headers)
                    self.assertEqual(status, 200)
                    data = json.loads(body)
                    self.assertEqual((data["service"], data["path"]), (service, f"/{diagnostic}"))
                    for private_header in (
                        "cookie",
                        "authorization",
                        "x-agent-token",
                        "x-tenant-id",
                        "x-user-id",
                    ):
                        self.assertNotIn(private_header, data["headers"])

            # Cookie auth survives query/header disagreement and the subrequest.
            cookie_headers = dict(headers, Cookie="sahool_at=fixture-valid-token")
            cookie_headers["Authorization"] = "Bearer invalid"
            status, _, body = self.request(
                "/api/raster/v1/tiles/1.png?access_token=invalid", cookie_headers
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                json.loads(body)["headers"]["authorization"], "Bearer fixture-valid-token"
            )
            self.assertNotIn("cookie", json.loads(body)["headers"], "raster got the cookie")
            auth_requests = backends["sahool-auth"].snapshot()
            verified = [r for r in auth_requests if r["path"] == "/v1/auth/verify"]
            self.assertTrue(verified)
            for request in verified:
                self.assertNotIn("x-tenant-id", request["headers"])
                self.assertNotIn("x-user-id", request["headers"])
                self.assertNotIn("x-agent-token", request["headers"])
                self.assertNotIn("cookie", request["headers"], "auth verify got the cookie")
                self.assertEqual(
                    request["headers"]["host"], f"sahool-auth:{backends['sahool-auth'].server_port}"
                )
            for path in (
                "/api/rag/search",
                "/tts/synthesize",
                "/api/ai-agronomist/chat",
                "/api/raster/v1/tile.png",
                "/api/remote-sensing-workspace/fields",
            ):
                self.assertEqual(self.request(path)[0], 401)
            for path, service in (
                ("/api/rag/search", "sahool-rag-retrieval"),
                ("/tts/synthesize", "sahool-tts-service"),
            ):
                status, _, body = self.request(path, cookie_headers, "POST", '{"text":"fixture"}')
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertEqual(data["service"], service)
                self.assertEqual(data["method"], "POST")
                self.assertEqual(data["body"], '{"text":"fixture"}')
                self.assertEqual(data["headers"]["authorization"], "Bearer fixture-valid-token")
                for key in ("x-agent-token", "x-user-id", "x-user-role", "cookie"):
                    self.assertNotIn(key, data["headers"])
            self.assertEqual(self.request("/_auth_verify", headers)[0], 404)
            self.assertEqual(self.request("/_auth_edge_sign", headers)[0], 404)

            # W0-09 (web-1/deploy-4/deploy-11): routes ported from nginx.v9.conf. Before them
            # every path below fell to the /api/ catch-all and reached the platform.
            spoofed = dict(
                headers,
                **{
                    "X-User-Role": "admin",
                    "X-Roles": "admin",
                    "X-Edge-Attestation": "forged",
                    "X-Canonical-Path": "/internal/seasons/other/accept",
                    "X-Season-Entry-Token": "client-token",
                    "X-Field-Tasks-Token": "client-token",
                    "X-Scout-Media-Token": "client-token",
                },
            )
            ported = [
                (
                    "GET",
                    "/api/v1/seasons?year=2026",
                    "sahool-scout-ingest",
                    "/internal/seasons?year=2026",
                    "x-season-entry-token",
                ),
                (
                    "POST",
                    "/api/v1/seasons/s1/draft",
                    "sahool-scout-ingest",
                    "/internal/seasons/s1/draft",
                    "x-season-entry-token",
                ),
                (
                    "GET",
                    "/api/v1/field-tasks/t1/cost?x=1",
                    "sahool-field-management",
                    "/internal/field-tasks/t1/cost?x=1",
                    "x-field-tasks-token",
                ),
                (
                    "POST",
                    "/api/v1/scouting-media/photos",
                    "sahool-scout-ingest",
                    "/internal/scouting-media/photos",
                    "x-scout-media-token",
                ),
            ]
            for method, path, service, target, token in ported:
                with self.subTest(ported=path):
                    self.eventually(
                        lambda p=path, m=method: self.request(p, spoofed, m, "{}")[0] == 200,
                        f"late DNS for {service}",
                    )
                    status, _, body = self.request(path, spoofed, method, "{}")
                    data = json.loads(body)
                    self.assertEqual(
                        (status, data["service"], data["path"]), (200, service, target)
                    )
                    self.assertEqual(data["method"], method)
                    self.assertEqual(data["headers"]["x-tenant-id"], "verified-tenant")
                    self.assertNotIn("x-agent-token", data["headers"])
                    # Unrendered config: the literal placeholder, never the client's value.
                    placeholder = {
                        "x-season-entry-token": "@SEASON_ENTRY_SERVICE_TOKEN@",
                        "x-field-tasks-token": "@FIELD_TASKS_SERVICE_TOKEN@",
                        "x-scout-media-token": "@SCOUT_MEDIA_SERVICE_TOKEN@",
                    }[token]
                    self.assertEqual(data["headers"][token], placeholder)
                    for other in {
                        "x-season-entry-token",
                        "x-field-tasks-token",
                        "x-scout-media-token",
                    } - {token}:
                        self.assertNotIn(other, data["headers"])
                    for key in ("x-roles", "x-edge-attestation", "x-canonical-path", "cookie"):
                        self.assertNotIn(key, data["headers"])
                    if "seasons" in path:
                        self.assertNotIn("x-user-id", data["headers"])
                        self.assertNotIn("x-user-role", data["headers"])
                    else:
                        self.assertEqual(data["headers"]["x-user-id"], "verified-user")
                        self.assertEqual(data["headers"]["x-user-role"], "farmer")
                    count = len(backends[service].snapshot())
                    self.assertEqual(self.request(path, method=method, body="{}")[0], 401)
                    self.assertEqual(len(backends[service].snapshot()), count)
            status, _, body = self.request(
                "/api/v1/scouting-media/photos",
                dict(headers, **{"X-Content-SHA256": "ab" * 32}),
                "POST",
                "img",
            )
            self.assertEqual(json.loads(body)["headers"]["x-content-sha256"], "ab" * 32)

            # Acceptance: identity and the destination-bound attestation come from edge-sign.
            status, _, body = self.request("/api/v1/seasons/s1/accept", spoofed, "POST", "{}")
            data = json.loads(body)
            self.assertEqual(
                (status, data["service"], data["path"]),
                (200, "sahool-scout-ingest", "/internal/seasons/s1/accept"),
            )
            self.assertEqual(data["headers"]["x-tenant-id"], "verified-tenant")
            self.assertEqual(data["headers"]["x-user-id"], "verified-user")
            self.assertEqual(data["headers"]["x-roles"], "reviewer")
            self.assertEqual(data["headers"]["x-edge-attestation"], "fixture-attestation")
            self.assertNotIn("x-canonical-path", data["headers"])
            self.assertNotIn("cookie", data["headers"], "season accept got the cookie")
            signs = [
                r for r in backends["sahool-auth"].snapshot() if r["path"] == "/v1/auth/edge-sign"
            ]
            self.assertTrue(signs)
            self.assertEqual(
                signs[-1]["headers"]["x-canonical-path"], "/internal/seasons/s1/accept"
            )
            self.assertEqual(signs[-1]["headers"]["x-canonical-method"], "POST")
            for key in ("x-tenant-id", "x-roles", "x-edge-attestation", "cookie"):
                self.assertNotIn(key, signs[-1]["headers"])
            count = len(backends["sahool-scout-ingest"].snapshot())
            self.assertEqual(self.request("/api/v1/seasons/s1/accept", method="POST")[0], 401)
            self.assertEqual(len(backends["sahool-scout-ingest"].snapshot()), count)

            # Simulation is a platform route; the platform checks the JWT itself.
            status, _, body = self.request("/api/v1/seasons/s1/simulate", spoofed, "POST", "{}")
            data = json.loads(body)
            self.assertEqual(
                (status, data["service"], data["path"]),
                (200, "sahool-platform", "/api/v1/seasons/s1/simulate"),
            )
            self.assertEqual(data["headers"]["authorization"], "Bearer fixture-valid-token")
            for key in ("x-tenant-id", "x-user-id", "x-user-role", "x-agent-token", "cookie"):
                self.assertNotIn(key, data["headers"])

            # COG tiles (deploy-11): an <img> carries only the cookie; the platform reads
            # Authorization only. The .png path must not be taken by the static-asset regex.
            tile = "/api/v1/gis/cloud-native/rasters/r1/tiles/1/2/3.png"
            status, _, body = self.request(tile, {"Cookie": "sahool_at=fixture-valid-token"})
            data = json.loads(body)
            self.assertEqual(
                (status, data["service"], data["path"]), (200, "sahool-platform", tile)
            )
            self.assertEqual(data["headers"]["authorization"], "Bearer fixture-valid-token")
            self.assertEqual(data["headers"]["x-tenant-id"], "verified-tenant")
            self.assertNotIn("cookie", data["headers"], "the bridged tile still sent the cookie")
            self.assertEqual(self.request(tile)[0], 401)
            status, _, body = self.request(
                "/api/ai-agronomist/chat?stream=0", headers, "POST", '{"text":"hello"}'
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["body"], '{"text":"hello"}')
            self.assertEqual(json.loads(body)["method"], "POST")
            status, _, body = self.request(
                "/ws/notifications?token=x",
                {"Upgrade": "websocket", "Connection": "upgrade", "Cookie": "theme=dark"},
            )
            self.assertEqual(status, 200)
            self.assertNotIn("cookie", json.loads(body)["headers"], "/ws/ forwards the Cookie")
            self.assertEqual(json.loads(body)["headers"]["upgrade"], "websocket")
            self.assertEqual(json.loads(body)["headers"]["connection"], "upgrade")
            for path, expected in (
                ("/api/indicators/redirect", "/api/indicators/destination"),
                ("/api/raster/redirect", "/api/raster/destination"),
                ("/auth/login/redirect", "/v1/auth/login/destination"),
            ):
                status, response_headers, _ = self.request(path, headers)
                self.assertEqual(status, 302)
                self.assertEqual(
                    response_headers["Location"], f"http://127.0.0.1:{self.port}{expected}"
                )

            # A missing auth backend must never authorize a protected request.
            dns.replace(
                {name: address for name, address in records.items() if name != "sahool-auth"}
            )
            self.eventually(lambda: self.request("/auth/login")[0] == 502, "auth DNS removal")
            count = len(backends["sahool-ai-agronomist"].snapshot())
            self.assertGreaterEqual(self.request("/api/ai-agronomist/chat", headers)[0], 500)
            self.assertEqual(len(backends["sahool-ai-agronomist"].snapshot()), count)
            self.assertEqual(self.request("/healthz")[0], 200)
            self.assertEqual(self.request("/readyz")[0], 200)
            self.assertEqual(self.request("/api/weather/forecast")[0], 200)
            self.assertFalse(
                [r for r in backends["sahool-platform"].snapshot() if r["path"] == "/readyz"],
                "gateway /readyz must never consult the platform",
            )

            # Container replacement: the same service name/port now has a new IP.
            replacement = serve(
                Backend(
                    "sahool-auth", "127.0.0.2", backends["sahool-auth"].server_port, "replacement"
                ),
                cleanup,
            )
            dns.replace(dict(records, **{"sahool-auth": "127.0.0.2"}))
            self.eventually(
                lambda: (
                    self.request("/auth/login")[0] == 200
                    and json.loads(self.request("/auth/login")[2])["instance"] == "replacement"
                ),
                "auth recovery on replacement IP",
            )
            self.assertEqual(self.request("/api/ai-agronomist/chat", headers)[0], 200)
            self.assertTrue(replacement.snapshot())
            self.assertEqual(self.process.pid, original_pid)
            self.assertIsNone(self.process.poll())
            self.assertNotIn("[emerg]", self.log.read_text())


#: محاولاتُ سحب الصورة وانتظارُ ما بينها (ثوانٍ). مقيس على #1125 (تشغيل 37122157444):
#: ``auth.docker.io`` أعاد ``connection reset by peer`` قبل أيّ اختبار، والإعادةُ نجحت.
#: الميزانيّةُ كلُّها يجب أن تسع داخل ``timeout-minutes`` لخطوة CI مع هامشٍ للاختبار نفسه
#: (الخطوةُ كاملةً ~36ث على main@76a5ca58)؛ يفرضها ``test_nginx_runtime_pull_retry``.
PULL_ATTEMPTS = 3
PULL_TIMEOUT_SECONDS = 60
PULL_BACKOFF_SECONDS = (5, 15)


def pull_budget_seconds():
    """أسوأُ زمنٍ للسحب: كلُّ المحاولات حتى مهلتها + كلُّ الانتظارات بينها."""
    return PULL_ATTEMPTS * PULL_TIMEOUT_SECONDS + sum(PULL_BACKOFF_SECONDS[: PULL_ATTEMPTS - 1])


def pull_image(image, *, run=subprocess.run, sleep=time.sleep):
    """``docker pull`` بإعادة محاولةٍ محدودة.

    يُعيد المحاولة على **أيّ** خروجٍ غير صفريّ أو انتهاء مهلة — رمزُ الخروج لا يميّز الانقطاعَ
    العابر من الفشل الدائم (مصادقة، وسمٌ مفقود، قرص)؛ فالدائمُ يكلّف المحاولاتِ الثلاث ثمّ يفشل
    بالخطأ نفسه. بعد آخر محاولة يُرفع آخرُ خطأ كما هو: لا يُتخطّى الاختبار ولا يُعدّ السحبُ ناجحاً.
    """
    for attempt in range(1, PULL_ATTEMPTS + 1):
        try:
            run(["docker", "pull", image], check=True, timeout=PULL_TIMEOUT_SECONDS)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if attempt == PULL_ATTEMPTS:
                raise
            wait = PULL_BACKOFF_SECONDS[min(attempt, len(PULL_BACKOFF_SECONDS)) - 1]
            print(
                f"docker pull {image} failed (attempt {attempt}/{PULL_ATTEMPTS}: "
                f"{type(exc).__name__}); retrying in {wait}s",
                flush=True,
            )
            sleep(wait)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--docker", action="store_true")
    mode.add_argument("--nginx", help="nginx binary compiled with http_auth_request_module")
    parser.add_argument("--profile", choices=("frontend", "v9"), default="frontend")
    parser.add_argument("--config", type=Path, help="override the selected profile's config")
    args = parser.parse_args()
    test_case = RuntimeContract
    default_config = FRONTEND / "nginx.conf"
    if args.profile == "v9":
        from nginx_v9_runtime_contract import V9RuntimeContract

        test_case = V9RuntimeContract
        default_config = FRONTEND.parent / "nginx/nginx.v9.conf"
    test_case.config = args.config or default_config
    if args.docker:
        image = re.findall(
            r"^FROM (public\.ecr\.aws/docker/library/nginx@sha256:[0-9a-f]{64})",
            (FRONTEND / "Dockerfile").read_text(),
            re.M,
        )[-1]
        if os.environ.get("GHCR_TOKEN"):
            # Only the exact original OCI index manifest is trusted. The
            # helper returns the verified local config ID (no registry pull
            # occurs during the actual nginx runtime contract test).
            root = FRONTEND.parent
            with tempfile.TemporaryDirectory(prefix="sahool-nginx-ci-") as folder:
                receipt = Path(folder) / "nginx-id"
                subprocess.run(
                    [
                        "bash",
                        str(root / "scripts/ci/pull_verified_ci_image.sh"),
                        image,
                        str(receipt),
                    ],
                    cwd=root,
                    check=True,
                )
                image = receipt.read_text(encoding="utf-8").strip()
        else:
            pull_image(image)

        def command(directory):
            return [
                "docker",
                "run",
                "--rm",
                "--network=host",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{directory}:{directory}",
                "--entrypoint",
                "nginx",
                image,
            ]

    else:

        def command(_directory):
            return [args.nginx]

    test_case.command = staticmethod(command)
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_case)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())


if __name__ == "__main__":
    main()
