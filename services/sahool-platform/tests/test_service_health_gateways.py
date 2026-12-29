"""C03 integration: both actual API locations -> Settings router -> isolated HTTP owners.

Uses local nginx when installed. Opt in to the disposable container on a Linux
Docker host with SAHOOL_TEST_NGINX_DOCKER=1. No production service is contacted.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Header, HTTPException

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services/sahool-platform"))
from api.platform_runtime import get_current_user  # noqa: E402
from api.routers import settings  # noqa: E402
from core.canonical_schemas import UserRole, UserSchema  # noqa: E402

PATH = "/api/v1/settings?view=service-health"
HOST = "127.0.0.1"


def _free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


@contextmanager
def _owner(name):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.path == "/readyz"
            assert not self.headers.get("Authorization") and not self.headers.get("Cookie")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "service": self.server.identity,
                        "status": "ready",
                        "private": "not-public",
                    }
                ).encode()
            )

    server = ThreadingHTTPServer((HOST, 0), Handler)
    server.identity = name
    thread = threading.Thread(target=server.serve_forever, args=(0.04,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextmanager
def _platform():
    app = FastAPI()
    app.include_router(settings.router)

    def principal(authorization: str = Header("")):
        if authorization != "Bearer local-test":
            raise HTTPException(401)
        return UserSchema("u", "t", UserRole.OWNER, "user")

    app.dependency_overrides[get_current_user] = principal
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host=HOST, port=port, log_level="error", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=3)


def _location(file, prefix):
    source = (ROOT / file).read_text()
    match = re.search(
        r"(?m)^ +location " + re.escape(prefix) + r" \{[^\n]*\n.*?^ +\}", source, re.S
    )
    assert match
    return re.sub(
        r"include\s+/etc/nginx/proxy_params.conf;",
        (ROOT / "nginx/proxy_params.conf").read_text(),
        match[0],
    ).replace("${PLATFORM_EDGE_TOKEN}", "local-test-edge")


@contextmanager
def _gateways(port, tmp_path):
    # The CI runner is unprivileged. Keep every writable path under the test's nginx prefix.
    conf = """pid nginx.pid;
error_log stderr;
events {}
http {
    access_log off;
    client_body_temp_path client-body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    uwsgi_temp_path uwsgi;
    scgi_temp_path scgi;
    proxy_headers_hash_bucket_size 128;
"""
    urls = []
    for file, prefix, upstream, zone in [
        ("frontend/nginx.conf", "/api/", "frontend_platform", "sahool_api"),
        ("nginx/nginx.v9.conf", "/api/v1/", "platform_backend", "api_limit"),
    ]:
        listen = _free_port()
        urls.append(f"http://{HOST}:{listen}{PATH}")
        conf += f"upstream {upstream} {{ server {HOST}:{port}; }}\n"
        conf += f"limit_req_zone $binary_remote_addr zone={zone}:1m rate=100r/s;\n"
        conf += f"server {{ listen {HOST}:{listen};\n" + _location(file, prefix) + "\n}\n"
    conf += "}\n"
    name = "c03-gateway-" + uuid.uuid4().hex[:12]
    docker = os.getenv("SAHOOL_TEST_NGINX_DOCKER") == "1"
    if docker:
        cmd = [
            "docker",
            "run",
            "-i",
            "--rm",
            "--network",
            "host",
            "--name",
            name,
            "--entrypoint",
            "sh",
            "nginx:1.28-alpine",
            "-c",
            "cat > /tmp/c03.conf && exec nginx -p /tmp/ -c /tmp/c03.conf -g 'daemon off;'",
        ]
    else:
        (tmp_path / "nginx.conf").write_text(conf)
        (tmp_path / "logs").mkdir()
        cmd = [
            "nginx",
            "-p",
            str(tmp_path),
            "-c",
            str(tmp_path / "nginx.conf"),
            "-g",
            "daemon off;",
        ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, text=True)
    try:
        proc.stdin.write(conf)
        proc.stdin.close()
        for _ in range(100):
            assert proc.poll() is None
            try:
                with socket.create_connection((HOST, listen), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("nginx failed to start")
        yield urls
    finally:
        if proc.poll() is None:
            if docker:
                subprocess.run(["docker", "stop", "-t", "2", name], check=True)
            else:
                proc.terminate()
        proc.wait(timeout=8)


@pytest.mark.integration
def test_gateways_isolate_owner_failures_and_foreign_200(monkeypatch, tmp_path):
    if not shutil.which("nginx") and os.getenv("SAHOOL_TEST_NGINX_DOCKER") != "1":
        pytest.skip("requires nginx or explicit Linux Docker opt-in")
    with ExitStack() as stack:
        owners = {}

        def start(card):
            identity, env, _ = settings.PROBES[card]
            owner = stack.enter_context(_owner(identity))
            monkeypatch.setenv(env, f"http://{HOST}:{owner.server_port}")
            owners[card] = owner

        monkeypatch.delenv("SAHOOL_SUPERVISOR_READINESS_FEED", raising=False)
        for card in settings.PROBES:
            if card != "supervisor-agent":
                start(card)
        port = stack.enter_context(_platform())
        urls = stack.enter_context(_gateways(port, tmp_path))
        client = stack.enter_context(httpx.Client(trust_env=False))
        for url in urls:
            assert client.get(url).status_code == 401

        def check(**exceptions):
            expected = {"supervisor-agent": "unknown", **dict.fromkeys(owners, "ok"), **exceptions}
            for url in urls:
                resp = client.get(url, headers={"Authorization": "Bearer local-test"})
                assert resp.status_code == 200 and "not-public" not in resp.text
                rows = resp.json()["services"]
                assert len(rows) == 7
                if "supervisor-agent" not in owners:
                    assert {
                        "name": "supervisor-agent",
                        "status": "unknown",
                        "latency": None,
                    } in rows
                assert {r["name"]: r["status"] for r in rows} == expected
            print("both gateways", exceptions or "all configured owners verified")

        check()
        start("supervisor-agent")
        check()
        for name in ("notification-agent", "auth-service"):
            owners[name].shutdown()
            owners[name].server_close()
            check(**{name: "error"})
            start(name)
        owners["auth-service"].identity = "sahool-platform"
        check(**{"auth-service": "unknown"})
